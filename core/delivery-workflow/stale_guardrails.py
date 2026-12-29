"""Lifecycle guardrails preventing stale already-merged work items and superseded-decision deadlocks.

Covers four deterministic, standard-library-only mechanisms:
- Method 1: Host-side read-only `prep` fact pre-injection (target-branch `git log` matches and
  referenced `D-xxx` decision status). Never relaxes `prep`'s read-only/no-shell boundary.
- Method 3: Lightweight decision-supersede propagation (`stale_decision`, strip `auto_start`,
  bump `prep_epoch` to invalidate `prep` and `prep-attempts.json`) without auto-closing items
  or opening per-item HITL spam cards.
- Method 4: Decoupled `nothing_to_do` follow-up cleanup items live in `run_outcome.py`
  (`MAX_FOLLOW_UPS`), `work_items.py` (`create_cleanup_followups`), and `autopilot.py`.
- Method 5: Periodic read-only external-merge reconciliation (`suspected_done`, strip `auto_start`,
  bump `prep_epoch` to trigger lightweight `prep` verification) using strong identifier boundaries
  only — zero natural-language keyword lists.
"""

from __future__ import annotations

import datetime as dt
import re
import threading
from pathlib import Path
from typing import Any, Callable

from data import label as record_label
import ready_reconcile

DECISION_STALE_STATUSES = frozenset({"superseded", "deprecated", "revoked"})
DECISION_REF_RE = re.compile(r"(?<![A-Za-z0-9_/-])(?:(\d+\.\d+\.\d+)/)?(D-(?:[0-9a-f]{8}|\d+))(?![A-Za-z0-9_-])")
STRONG_ID_RE = re.compile(r"^(?:IN|WI)-[A-Za-z0-9-]+$")
ISSUE_REF_IN_TEXT_RE = re.compile(r"(?<![A-Za-z0-9_/#])#(\d+)(?![0-9])")
ISSUE_URL_RE = re.compile(r"/([^/]+)/-/issues/(\d+)|/([^/]+)/issues/(\d+)|/([^/]+)/-/merge_requests/(\d+)|/([^/]+)/pull/(\d+)")
STRUCTURED_REF_ISSUE_RE = re.compile(r"(?:^|:)(?:issue|bug|mr|pr):(\d+)$", re.IGNORECASE)
STRUCTURED_REF_HASH_RE = re.compile(r"(?:^|[:/\s])#(\d+)(?![0-9])")
STALE_PROPAGATION_STATES = frozenset({"intake", "ready", "needs_info"})
RECONCILE_MERGED_STATES = frozenset({"intake", "ready"})
OPEN_EXCLUSIVITY_STATES = frozenset({
    "intake", "needs_info", "ready", "deferred",
    "in_progress", "verifying", "released", "done",
})

DEFAULT_RECONCILE_MERGED_INTERVAL_S = 21600
DEFAULT_RECONCILE_MERGED_MIN_AGE_HOURS = 24.0
DEFAULT_RECONCILE_MERGED_COMMIT_WINDOW = 1000
MAX_PREP_COMMIT_MATCHES = 15
PREP_COMMIT_WINDOW = 500
PREP_GIT_TIMEOUT_S = 10

_LOG_SEP_FIELD = "\x1f"
_LOG_SEP_REC = "\x1e"
_PROPAGATION_GUARD = threading.local()


def _utcnow(now_dt: dt.datetime | None = None) -> dt.datetime:
    return (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)


def _iso(now_dt: dt.datetime | None = None) -> str:
    return _utcnow(now_dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _decision_label(rec: dict) -> str:
    data = rec.get("data") or {}
    if rec.get("full_number") or rec.get("number") or rec.get("alias"):
        return record_label(rec)
    legacy = data.get("legacy") or []
    if isinstance(legacy, list):
        for tok in legacy:
            if isinstance(tok, str) and tok.strip():
                return tok.strip()
    return str(rec.get("id") or "")


def _iter_item_texts(item: dict) -> list[str]:
    texts: list[str] = []
    for key in ("title", "summary"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            texts.append(val)
    links = item.get("links")
    if isinstance(links, list):
        for lk in links:
            if isinstance(lk, str) and lk.strip():
                texts.append(lk)
    return texts


def _add_unique(out: list[str], seen: set[str], value: Any) -> None:
    if not isinstance(value, str):
        return
    tok = value.strip()
    if len(tok) < 2 or tok in seen:
        return
    seen.add(tok)
    out.append(tok)


def extract_decision_refs(item: dict, *, include_graph_links: list[str] | None = None) -> list[str]:
    """Extract decision references (`D-xxx`, `D-deadbeef`, `X.Y.Z/D-xxx`) from item fields and links."""
    out: list[str] = []
    seen: set[str] = set()
    for text in _iter_item_texts(item):
        for m in DECISION_REF_RE.finditer(text):
            ver, bare = m.group(1), m.group(2)
            _add_unique(out, seen, f"{ver}/{bare}" if ver else bare)
    raw_ref = item.get("ref")
    if isinstance(raw_ref, str):
        for m in DECISION_REF_RE.finditer(raw_ref):
            ver, bare = m.group(1), m.group(2)
            _add_unique(out, seen, f"{ver}/{bare}" if ver else bare)
    for extra in include_graph_links or ():
        _add_unique(out, seen, extra)
    return out


def extract_item_ref_tokens(item: dict) -> list[str]:
    """Extract structural reference tokens for host-side `git log` matching in Method 1."""
    out: list[str] = []
    seen: set[str] = set()
    for key in ("number", "full_number", "alias"):
        _add_unique(out, seen, item.get(key))
    legacy = item.get("legacy")
    if isinstance(legacy, list):
        for tok in legacy:
            _add_unique(out, seen, tok)
    raw_ref = item.get("ref")
    if isinstance(raw_ref, str) and raw_ref.strip():
        r = raw_ref.strip()
        if STRONG_ID_RE.match(r):
            _add_unique(out, seen, r)
        for m in STRUCTURED_REF_ISSUE_RE.finditer(r):
            _add_unique(out, seen, f"#{m.group(1)}")
        for m in STRUCTURED_REF_HASH_RE.finditer(r):
            _add_unique(out, seen, f"#{m.group(1)}")
    for text in _iter_item_texts(item):
        for m in ISSUE_REF_IN_TEXT_RE.finditer(text):
            _add_unique(out, seen, f"#{m.group(1)}")
        for m in ISSUE_URL_RE.finditer(text):
            num = m.group(2) or m.group(4) or m.group(6) or m.group(8)
            if num:
                _add_unique(out, seen, f"#{num}")
        for m in DECISION_REF_RE.finditer(text):
            ver, bare = m.group(1), m.group(2)
            if ver:
                _add_unique(out, seen, f"{ver}/{bare}")
            _add_unique(out, seen, bare)
    return out


def _compile_token_regex(token: str) -> re.Pattern[str]:
    if token.startswith("#"):
        return re.compile(rf"(?<![A-Za-z0-9_/#]){re.escape(token)}(?![0-9])")
    if "/" in token:
        return re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(token)}(?![A-Za-z0-9_-])")
    return re.compile(rf"(?<![A-Za-z0-9_/-]){re.escape(token)}(?![A-Za-z0-9_-])")


def extract_graph_decision_refs(rec: dict | None) -> list[str]:
    """Extract linked decision IDs (`derived_from`/`relates` out, `applies_to` in) from a store record."""
    if not isinstance(rec, dict):
        return []
    out: list[str] = []
    seen: set[str] = set()
    graph = rec.get("links") or {}
    for edge in graph.get("out") or []:
        if edge.get("rel") in ("derived_from", "relates"):
            _add_unique(out, seen, edge.get("dst") if str(edge.get("dst") or "").startswith("dec-") else None)
    for edge in graph.get("in") or []:
        if edge.get("rel") == "applies_to":
            _add_unique(out, seen, edge.get("src") if str(edge.get("src") or "").startswith("dec-") else None)
    return out


def _read_repo_log(repo_path: Path, target_ref: str, *, recent_window: int, timeout: int) -> list[tuple[str, str, str]]:
    """Run one bounded read-only `git log` call and return `[(sha, subject, body), ...]`."""
    proc = ready_reconcile._git(
        repo_path,
        "log",
        f"-n{int(recent_window)}",
        f"--format=%H{_LOG_SEP_FIELD}%s{_LOG_SEP_FIELD}%b{_LOG_SEP_REC}",
        target_ref,
        timeout=timeout,
    )
    if proc is None or proc.returncode != 0 or not proc.stdout:
        return []
    commits: list[tuple[str, str, str]] = []
    for chunk in proc.stdout.split(_LOG_SEP_REC):
        rec = chunk.lstrip("\n")
        if not rec:
            continue
        parts = rec.split(_LOG_SEP_FIELD, 2)
        if len(parts) < 2:
            continue
        sha = parts[0].strip()
        subject = parts[1].strip()
        body = parts[2].strip() if len(parts) > 2 else ""
        if sha:
            commits.append((sha, subject, body))
    return commits


def _resolve_target_ref(entry: dict) -> tuple[Path | None, str | None]:
    repo_raw = entry.get("repo")
    clone_raw = entry.get("clone")
    repo_path = Path(repo_raw) if isinstance(repo_raw, str) and repo_raw else None
    clone_path = Path(clone_raw) if isinstance(clone_raw, str) and clone_raw else None
    if repo_path is not None and repo_path.is_dir():
        refs = ready_reconcile.target_refs_for_repo(
            repo_path,
            base=entry.get("base") if isinstance(entry.get("base"), str) else None,
            base_branch=entry.get("base_branch") if isinstance(entry.get("base_branch"), str) else None,
        )
        if refs:
            return repo_path, refs[0]
        return repo_path, "HEAD"
    if clone_path is not None and clone_path.is_dir():
        return clone_path, "HEAD"
    return None, None


def match_target_branch_commits(
    entries: list[dict],
    tokens: list[str],
    *,
    limit: int = MAX_PREP_COMMIT_MATCHES,
    recent_window: int = PREP_COMMIT_WINDOW,
    timeout: int = PREP_GIT_TIMEOUT_S,
) -> list[dict]:
    """Match bounded target-branch `git log` commits against structural reference tokens."""
    if not entries or not tokens or limit <= 0:
        return []
    compiled = [(tok, _compile_token_regex(tok)) for tok in tokens if isinstance(tok, str) and len(tok) >= 2]
    if not compiled:
        return []
    matches: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        if len(matches) >= limit:
            break
        repo_name = str(entry.get("name") or Path(str(entry.get("repo") or entry.get("clone") or "repo")).name)
        git_path, target_ref = _resolve_target_ref(entry)
        if git_path is None or not target_ref:
            continue
        for sha, subject, body in _read_repo_log(git_path, target_ref, recent_window=recent_window, timeout=timeout):
            hay = f"{subject}\n{body}" if body else subject
            matched_tok = next((tok for tok, pat in compiled if pat.search(hay)), None)
            if matched_tok is None:
                continue
            key = (repo_name, sha)
            if key in seen:
                continue
            seen.add(key)
            matches.append({
                "repo": repo_name,
                "branch": target_ref,
                "sha": sha[:12],
                "subject": subject[:200],
                "token": matched_tok,
            })
            if len(matches) >= limit:
                break
    return matches


def _fetch_records_map(db: Any, refs: list[str]) -> dict[str, dict]:
    unique = list(dict.fromkeys(r for r in refs if isinstance(r, str) and r.strip()))
    if not unique:
        return {}
    try:
        rows = db.get_many(unique)
    except Exception:  # noqa: BLE001 - host pre-injection never fails prep
        return {}
    out: dict[str, dict] = {}
    for ref, rec in zip(unique, rows):
        if isinstance(rec, dict) and "error" not in rec and rec.get("id"):
            out[ref] = rec
            out[rec["id"]] = rec
    return out


def _as_ref_list(raw: Any) -> list[str]:
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    if isinstance(raw, list):
        return [x.strip() for x in raw if isinstance(x, str) and x.strip()]
    return []


def lookup_decision_statuses(db: Any, refs: list[str]) -> list[dict]:
    """Read-only lookup of referenced decisions, resolving `superseded_by` and `revised_by` chains."""
    if db is None or not refs:
        return []
    unique_refs = list(dict.fromkeys(r.strip() for r in refs if isinstance(r, str) and r.strip()))
    if not unique_refs:
        return []
    rec_map = _fetch_records_map(db, unique_refs)
    # Fallback for versioned legacy refs (e.g. `1.2.3/D-882`) stored only under bare alias/legacy `D-882`.
    fallback_pairs: list[tuple[str, str]] = []
    for ref in unique_refs:
        if ref not in rec_map:
            m = DECISION_REF_RE.fullmatch(ref)
            if m and m.group(1):
                fallback_pairs.append((ref, m.group(2)))
    if fallback_pairs:
        fb_map = _fetch_records_map(db, [bare for _, bare in fallback_pairs])
        for orig_ref, bare in fallback_pairs:
            if bare in fb_map:
                rec_map[orig_ref] = fb_map[bare]

    newer_ids: list[str] = []
    for ref in unique_refs:
        rec = rec_map.get(ref)
        if not rec or rec.get("kind") != "decision":
            continue
        for edge in (rec.get("links") or {}).get("in") or []:
            if edge.get("rel") in ("supersedes", "revises") and isinstance(edge.get("src"), str):
                newer_ids.append(edge["src"])
        data = rec.get("data") or {}
        for key in ("superseded_by", "revised_by"):
            newer_ids.extend(_as_ref_list(data.get(key)))
    newer_map = _fetch_records_map(db, newer_ids)

    def _summarize_newer(nid: str) -> dict:
        nrec = newer_map.get(nid)
        if not nrec:
            return {"ref": nid, "title": "", "status": "unknown"}
        ndata = nrec.get("data") or {}
        return {
            "ref": _decision_label(nrec),
            "id": nrec["id"],
            "title": str(ndata.get("title") or "")[:160],
            "status": str(ndata.get("status") or ""),
        }

    results: list[dict] = []
    for ref in unique_refs:
        rec = rec_map.get(ref)
        if not rec or rec.get("kind") != "decision":
            continue
        data = rec.get("data") or {}
        status = str(data.get("status") or "")
        sup_refs: list[str] = []
        rev_refs: list[str] = []
        for edge in (rec.get("links") or {}).get("in") or []:
            src = edge.get("src")
            if not isinstance(src, str) or not src:
                continue
            if edge.get("rel") == "supersedes" and src not in sup_refs:
                sup_refs.append(src)
            elif edge.get("rel") == "revises" and src not in rev_refs:
                rev_refs.append(src)
        for sref in _as_ref_list(data.get("superseded_by")):
            if sref not in sup_refs:
                sup_refs.append(sref)
        for rref in _as_ref_list(data.get("revised_by")):
            if rref not in rev_refs:
                rev_refs.append(rref)
        sup_info = [_summarize_newer(x) for x in sup_refs]
        rev_info = [_summarize_newer(x) for x in rev_refs]
        is_stale = status in DECISION_STALE_STATUSES or bool(sup_info) or bool(rev_info)
        results.append({
            "ref": ref,
            "id": rec["id"],
            "status": status,
            "title": str(data.get("title") or "")[:160],
            "stale": is_stale,
            "superseded_by": sup_info,
            "revised_by": rev_info,
        })
    return results


def format_prep_host_context(
    commit_matches: list[dict],
    decision_statuses: list[dict],
    stale_decisions: list[dict] | None = None,
) -> str:
    """Format host-collected commit, decision status, and existing stale markers for `PREP_PROMPT`."""
    lines: list[str] = []
    if commit_matches:
        lines.append("Matched target-branch commits:")
        for c in commit_matches:
            lines.append(
                f"- [{c.get('repo')} {c.get('branch')}] {c.get('sha')} {c.get('subject')} (matched {c.get('token')})"
            )
    if decision_statuses:
        lines.append("Referenced decisions status:")
        for d in decision_statuses:
            tags: list[str] = []
            if d.get("superseded_by"):
                newer = ", ".join(
                    f"{n['ref']}" + (f" ({n['title']})" if n.get("title") else "")
                    for n in d["superseded_by"]
                )
                tags.append(f"SUPERSEDED by {newer}")
            if d.get("revised_by"):
                newer = ", ".join(
                    f"{n['ref']}" + (f" ({n['title']})" if n.get("title") else "")
                    for n in d["revised_by"]
                )
                tags.append(f"REVISED by {newer}")
            if not tags and str(d.get("status") or "") in DECISION_STALE_STATUSES:
                tags.append(str(d["status"]).upper())
            flag = f" [{' ; '.join(tags)}]" if tags else f" [status={d.get('status') or 'unknown'}]"
            title = f": {d['title']}" if d.get("title") else ""
            lines.append(f"- {d['ref']}{flag}{title}")
    if stale_decisions:
        lines.append("Existing stale_decision markers:")
        for sd in stale_decisions:
            if not isinstance(sd, dict) or not sd.get("old_decision"):
                continue
            newer = f" -> {sd['new_decision']}" if sd.get("new_decision") else ""
            rel = sd.get("relation") or "supersedes"
            reason = f": {sd['reason']}" if sd.get("reason") else ""
            lines.append(f"- {sd['old_decision']} ({rel}){newer}{reason}")
    return ("\n".join(lines) + "\n") if lines else ""


def _decision_match_patterns(rec: dict) -> tuple[str, list[re.Pattern[str]], set[str]]:
    """Build exact-boundary text regexes and ID set identifying `rec`."""
    data = rec.get("data") or {}
    label_ref = _decision_label(rec)
    ids = {str(rec["id"])}
    tokens: set[str] = {str(rec["id"])}
    for key in ("alias", "number", "full_number"):
        val = rec.get(key)
        if isinstance(val, str) and val.strip():
            tokens.add(val.strip())
    bare_versions: set[str] = set()
    legacy = data.get("legacy")
    if isinstance(legacy, list):
        for tok in legacy:
            if isinstance(tok, str) and tok.strip():
                t = tok.strip()
                tokens.add(t)
                m = DECISION_REF_RE.fullmatch(t)
                if m and m.group(1):
                    bare_versions.add(m.group(2))
    patterns: list[re.Pattern[str]] = []
    for tok in sorted(tokens, key=len, reverse=True):
        patterns.append(re.compile(rf"(?<![A-Za-z0-9_/-]){re.escape(tok)}(?![A-Za-z0-9_-])"))
    # Bare `D-882` matches `D-882` without another `X.Y.Z/` version prefix so `2.0.0/D-882` won't collide.
    for bare in sorted(bare_versions):
        patterns.append(re.compile(rf"(?<![A-Za-z0-9_./-]){re.escape(bare)}(?![A-Za-z0-9_-])"))
    return label_ref, patterns, ids


def _work_item_references_decision(rec: dict, patterns: list[re.Pattern[str]], dec_ids: set[str]) -> bool:
    data = rec.get("data") or {}
    for text in _iter_item_texts(data):
        if any(pat.search(text) for pat in patterns):
            return True
    graph = rec.get("links") or {}
    for edge in graph.get("out") or []:
        if edge.get("rel") in ("derived_from", "relates") and edge.get("dst") in dec_ids:
            return True
    for edge in graph.get("in") or []:
        if edge.get("rel") == "applies_to" and edge.get("src") in dec_ids:
            return True
    return False


def build_stale_decision_patch(
    data: dict,
    entries: list[dict],
    *,
    by: str,
    invalidate_prep: bool,
    now_iso: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Compute an idempotent `(patch, info)` pair for `stale_decision` propagation, or `(None, None)`."""
    existing = [dict(x) for x in (data.get("stale_decision") or []) if isinstance(x, dict)]
    existing_keys = {
        (str(x.get("old_decision") or ""), str(x.get("new_decision") or ""), str(x.get("relation") or ""))
        for x in existing
    }
    added: list[dict] = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        old_d = str(entry.get("old_decision") or "").strip()
        new_d = str(entry.get("new_decision") or "").strip()
        rel = str(entry.get("relation") or "supersedes").strip() or "supersedes"
        key = (old_d, new_d, rel)
        if not old_d or key in existing_keys:
            continue
        existing_keys.add(key)
        cleaned = {
            "old_decision": old_d,
            "new_decision": new_d,
            "relation": rel,
            "detected_at": str(entry.get("detected_at") or now_iso),
        }
        if entry.get("reason"):
            cleaned["reason"] = str(entry["reason"])[:300]
        added.append(cleaned)
    stripped = data.get("auto_start") is True
    if not added and not stripped:
        return None, None
    patch: dict[str, Any] = {"updated_at": now_iso}
    if added:
        patch["stale_decision"] = [*existing, *added]
    if stripped:
        patch["auto_start"] = False
    if invalidate_prep:
        patch["prep_epoch"] = int(data.get("prep_epoch") or 0) + 1
    hist = list(data.get("history") or [])
    hist.append({
        "at": now_iso,
        "by": by,
        "event": "stale_decision",
        **({"entries": added} if added else {}),
        **({"auto_start_stripped": True} if stripped else {}),
        **({"prep_invalidated": True} if invalidate_prep else {}),
    })
    patch["history"] = hist
    return patch, {"added": added, "auto_start_stripped": stripped, "prep_invalidated": invalidate_prep}


def _update_work_item_stale_decision(
    db: Any,
    wi_id: str,
    entries: list[dict],
    *,
    by: str,
    invalidate_prep: bool,
    now_iso: str,
) -> dict | None:
    """Idempotently record `stale_decision`, strip `auto_start`, and optionally bump `prep_epoch`."""
    for attempt in range(3):
        rec = db.get(wi_id)
        if not isinstance(rec, dict) or rec.get("kind") != "work_item":
            return None
        cur_data = rec.get("data") or {}
        if cur_data.get("status") not in STALE_PROPAGATION_STATES:
            return None
        patch, info = build_stale_decision_patch(
            cur_data, entries, by=by, invalidate_prep=invalidate_prep, now_iso=now_iso,
        )
        if patch is None or info is None:
            return None
        try:
            db.update(wi_id, patch, expect_rev=rec["rev"])
            return {"id": wi_id, "alias": rec.get("alias"), **info}
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "exit_code", None) == 3 and attempt < 2:
                continue
            raise
    return None


def propagate_decision_supersede(
    db: Any,
    *,
    new_decision_ref: str | None = None,
    old_decision_refs: list[str] | None = None,
    relation: str = "supersedes",
    by: str = "loome:decision-sync",
    now_iso: str | None = None,
) -> dict:
    """Propagate a decision supersede/revise event to referencing open `work_item` records."""
    if db is None or not old_decision_refs:
        return {"updated": [], "scanned": 0}
    ts = now_iso or _iso()
    refs_to_fetch = list(old_decision_refs)
    if new_decision_ref:
        refs_to_fetch.append(new_decision_ref)
    rec_map = _fetch_records_map(db, refs_to_fetch)

    new_label = str(new_decision_ref or "")
    if new_decision_ref and new_decision_ref in rec_map:
        new_label = _decision_label(rec_map[new_decision_ref])

    old_matchers: list[tuple[str, list[re.Pattern[str]], set[str]]] = []
    seen_old: set[str] = set()
    for oref in old_decision_refs:
        orec = rec_map.get(oref)
        if not orec or orec.get("kind") != "decision" or orec["id"] in seen_old:
            continue
        seen_old.add(orec["id"])
        old_matchers.append(_decision_match_patterns(orec))
    if not old_matchers:
        return {"updated": [], "scanned": 0}

    try:
        all_wis = db.q(kind="work_item", limit=0)
    except Exception:  # noqa: BLE001 - uninitialized or unrelated store skips cleanly
        return {"updated": [], "scanned": 0, "failed": []}

    cand_ids = [
        r["id"] for r in all_wis
        if isinstance(r, dict)
        and r.get("id")
        and (r.get("data") or {}).get("status") in STALE_PROPAGATION_STATES
    ]
    if not cand_ids:
        return {"updated": [], "scanned": 0, "failed": []}

    full_map = _fetch_records_map(db, cand_ids)
    updated: list[dict] = []
    failed: list[dict] = []
    for wi_id in cand_ids:
        rec = full_map.get(wi_id)
        if not rec:
            continue
        matched_entries: list[dict] = []
        for old_label, patterns, dec_ids in old_matchers:
            if _work_item_references_decision(rec, patterns, dec_ids):
                matched_entries.append({
                    "old_decision": old_label,
                    "new_decision": new_label,
                    "relation": relation,
                    "detected_at": ts,
                })
        if not matched_entries:
            continue
        try:
            res = _update_work_item_stale_decision(
                db, wi_id, matched_entries, by=by, invalidate_prep=True, now_iso=ts,
            )
            if res is not None:
                updated.append(res)
        except Exception as exc:  # noqa: BLE001 - isolate per-item conflicts/errors so remaining items still update
            failed.append({"id": wi_id, "error": f"{type(exc).__name__}: {exc}"})
    return {"updated": updated, "scanned": len(cand_ids), "failed": failed}


def propagate_from_data_write(
    db: Any,
    *,
    op: str,
    kind: str | None = None,
    ref: str | None = None,
    rel: str | None = None,
    dst: str | None = None,
    payload: dict | None = None,
    record: dict | None = None,
) -> dict | None:
    """Best-effort re-entrancy-guarded hook triggered by `data.py` decision writes/links."""
    if getattr(_PROPAGATION_GUARD, "active", False):
        return None
    tasks: list[tuple[str | None, list[str], str]] = []
    if op == "link" and rel in ("supersedes", "revises") and ref and dst:
        tasks.append((str(ref), [str(dst)], str(rel)))
    elif op in ("add", "update"):
        rec_kind = kind or (record.get("kind") if isinstance(record, dict) else None)
        if rec_kind != "decision":
            return None
        data = payload if isinstance(payload, dict) else {}
        sup = _as_ref_list(data.get("supersedes"))
        rev = _as_ref_list(data.get("revises"))
        status = str(data.get("status") or "")
        rec_id = (record.get("id") if isinstance(record, dict) else None) or ref
        if sup:
            tasks.append((str(rec_id) if rec_id else None, sup, "supersedes"))
        if rev:
            tasks.append((str(rec_id) if rec_id else None, rev, "revises"))
        if not sup and not rev and status in DECISION_STALE_STATUSES and rec_id:
            new_ref = ", ".join(_as_ref_list(data.get("superseded_by"))) or ""
            tasks.append((new_ref, [str(rec_id)], "supersedes"))
    if not tasks:
        return None

    _PROPAGATION_GUARD.active = True
    try:
        updated: list[dict] = []
        failed: list[dict] = []
        scanned = 0
        for new_ref, old_refs, relation in tasks:
            try:
                res = propagate_decision_supersede(
                    db, new_decision_ref=new_ref, old_decision_refs=old_refs, relation=relation,
                )
                updated.extend(res.get("updated") or [])
                failed.extend(res.get("failed") or [])
                scanned = max(scanned, int(res.get("scanned") or 0))
            except Exception as exc:  # noqa: BLE001 - isolate each task so sibling relations still propagate
                failed.append({
                    "relation": relation,
                    "old_decision_refs": list(old_refs),
                    "error": f"{type(exc).__name__}: {exc}",
                })
        out: dict[str, Any] = {"updated": updated, "scanned": scanned}
        if failed:
            out["failed"] = failed
        return out
    finally:
        _PROPAGATION_GUARD.active = False


def propagate_from_data_cli_args(
    db_path: str | None,
    args: list[str],
    *,
    stdout_text: str | None = None,
) -> dict | None:
    """Parse `delivery.py data ...` arguments/envelope after a successful write and run Method 3."""
    import json as json_mod
    import data as data_mod

    if "--dry-run" in args:
        return None
    rest = list(args)
    eff_db = db_path
    while rest:
        if rest[0] == "--db" and len(rest) >= 2:
            eff_db = rest[1]
            rest = rest[2:]
        elif rest[0].startswith("--db="):
            eff_db = rest[0].split("=", 1)[1]
            rest = rest[1:]
        elif rest[0] == "--no-sync":
            rest = rest[1:]
        else:
            break
    if not rest:
        return None
    cmd = rest[0]
    if cmd == "link" and len(rest) >= 4:
        src, rel, dst = rest[1], rest[2], rest[3]
        if rel not in ("supersedes", "revises"):
            return None
        db = data_mod.Data(eff_db, no_sync=True)
        return propagate_from_data_write(db, op="link", ref=src, rel=rel, dst=dst)
    if cmd in ("add", "update") and isinstance(stdout_text, str) and stdout_text.strip():
        try:
            env = json_mod.loads(stdout_text.strip().splitlines()[-1])
        except ValueError:
            return None
        rec = ((env.get("data") or {}).get("record")) if isinstance(env, dict) and env.get("ok") else None
        if not isinstance(rec, dict) or rec.get("kind") != "decision":
            return None
        data = rec.get("data") or {}
        if not (data.get("supersedes") or data.get("revises")):
            return None
        db = data_mod.Data(eff_db, no_sync=True)
        return propagate_from_data_write(
            db, op=cmd, kind="decision", ref=rec.get("id"), payload=data, record=rec,
        )
    return None


def _exclusive_decisions_across_open_items(items: list[dict]) -> set[str]:
    """Return `D-...` bare IDs referenced by at most one open work item."""
    counts: dict[str, set[str]] = {}
    for it in items:
        if it.get("status") not in OPEN_EXCLUSIVITY_STATES:
            continue
        wi_id = str(it.get("_id") or it.get("id") or "")
        for text in _iter_item_texts(it):
            for m in DECISION_REF_RE.finditer(text):
                bare = m.group(2)
                counts.setdefault(bare, set()).add(wi_id)
    return {bare for bare, wi_ids in counts.items() if len(wi_ids) == 1}


def _repo_slug_matches(url_slug: str | None, repo_name: str | None) -> bool:
    if not url_slug or not repo_name:
        return True
    norm_url = url_slug.strip().lower()
    norm_repo = repo_name.strip().lower()
    return norm_url == norm_repo or norm_url.endswith(f"/{norm_repo}")


def extract_strong_merge_tokens(
    item: dict,
    *,
    repo_name: str | None = None,
    exclusive_decisions: set[str] | None = None,
) -> list[tuple[str, str]]:
    """Extract high-precision commit tokens `(kind, token)` for external-merge reconciliation."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(kind: str, val: Any) -> None:
        if not isinstance(val, str):
            return
        tok = val.strip()
        if not tok or tok in seen:
            return
        seen.add(tok)
        out.append((kind, tok))

    nums = item.get("_numbers") if isinstance(item.get("_numbers"), dict) else {}
    for key in ("full_number", "number"):
        for src_map in (item, nums):
            val = src_map.get(key)
            if isinstance(val, str) and val.strip():
                _add("number", val)
    _add("alias", item.get("_alias") or item.get("alias"))
    for tok in item.get("legacy") or ():
        if isinstance(tok, str) and STRONG_ID_RE.match(tok.strip()):
            _add("legacy", tok)

    raw_ref = item.get("ref")
    if isinstance(raw_ref, str) and raw_ref.strip():
        r = raw_ref.strip()
        if STRONG_ID_RE.match(r):
            _add("ref", r)
        parts = r.split(":")
        embedded_repo = parts[1] if len(parts) >= 4 else None
        if _repo_slug_matches(embedded_repo, repo_name):
            for m in STRUCTURED_REF_ISSUE_RE.finditer(r):
                _add("issue", f"#{m.group(1)}")
            for m in STRUCTURED_REF_HASH_RE.finditer(r):
                _add("issue", f"#{m.group(1)}")

    links = item.get("links")
    if isinstance(links, list):
        for lk in links:
            if not isinstance(lk, str):
                continue
            for m in ISSUE_URL_RE.finditer(lk):
                slug = m.group(1) or m.group(3) or m.group(5) or m.group(7)
                num = m.group(2) or m.group(4) or m.group(6) or m.group(8)
                if num and _repo_slug_matches(slug, repo_name):
                    _add("issue", f"#{num}")

    if exclusive_decisions:
        for text in _iter_item_texts(item):
            for m in DECISION_REF_RE.finditer(text):
                ver, bare = m.group(1), m.group(2)
                if bare in exclusive_decisions:
                    if ver:
                        _add("decision", f"{ver}/{bare}")
                    _add("decision", bare)
    return out


def _ref_commit(repo_path: Path, ref: str) -> str | None:
    proc = ready_reconcile._git(repo_path, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if proc is None or proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha if sha else None


def reconcile_merged_items(
    q: Any,
    *,
    resolve_repo: Callable[[str], Path | None] | None = None,
    busy_ids: set[str] | None = None,
    apply: bool = True,
    min_age_hours: float = DEFAULT_RECONCILE_MERGED_MIN_AGE_HOURS,
    commit_window: int = DEFAULT_RECONCILE_MERGED_COMMIT_WINDOW,
    now_dt: dt.datetime | None = None,
) -> dict:
    """Scan aged open `intake`/`ready` work items for strong target-branch commit references."""
    ts_dt = _utcnow(now_dt)
    ts = _iso(ts_dt)
    busy = set(busy_ids or ())
    all_items = q.all()
    exclusive_decs = _exclusive_decisions_across_open_items(all_items)
    log_cache: dict[tuple[str, str], tuple[str, list[tuple[str, str, str]]]] = {}

    scanned = 0
    matched = 0
    skipped = 0
    flagged: list[dict] = []

    for item in all_items:
        if (item.get("bucket") or "work") != "work":
            continue
        if item.get("status") not in RECONCILE_MERGED_STATES:
            continue
        wi_id = str(item.get("_id") or item.get("id") or "")
        if not wi_id or wi_id in busy:
            skipped += 1
            continue
        created_at = _parse_iso(item.get("received_at") or item.get("created_at"))
        if created_at is not None and min_age_hours > 0:
            age_h = (ts_dt - created_at).total_seconds() / 3600.0
            if age_h < min_age_hours:
                skipped += 1
                continue
        repos = [r for r in (item.get("repos") or []) if isinstance(r, str) and r.strip()]
        if not repos or resolve_repo is None:
            skipped += 1
            continue
        scanned += 1
        prev_sd = item.get("suspected_done") if isinstance(item.get("suspected_done"), dict) else {}
        prev_repos: dict[str, dict] = {}
        if isinstance(prev_sd.get("repos"), dict):
            prev_repos = {
                str(k): dict(v) for k, v in prev_sd["repos"].items()
                if isinstance(k, str) and isinstance(v, dict)
            }
        elif prev_sd.get("repo") and prev_sd.get("target_head"):
            prev_repos[str(prev_sd["repo"])] = {
                "branch": prev_sd.get("branch"),
                "target_head": prev_sd.get("target_head"),
                "matched_commits": list(prev_sd.get("matched_commits") or []),
            }

        repo_updates: dict[str, dict] = {}
        new_hits_flat: list[dict] = []
        primary_repo: str | None = None
        for repo_name in repos:
            repo_path = resolve_repo(repo_name)
            if repo_path is None or not Path(repo_path).is_dir():
                continue
            repo_path = Path(repo_path)
            target_refs = ready_reconcile.target_refs_for_repo(
                repo_path,
                base=item.get("branch") if isinstance(item.get("branch"), str) else None,
                base_branch=item.get("branch") if isinstance(item.get("branch"), str) else None,
            )
            target_ref = target_refs[0] if target_refs else "HEAD"
            cache_key = (str(repo_path.resolve()), target_ref)
            if cache_key not in log_cache:
                head_sha = _ref_commit(repo_path, target_ref) or ""
                commits = (
                    _read_repo_log(repo_path, target_ref, recent_window=commit_window, timeout=15)
                    if head_sha else []
                )
                log_cache[cache_key] = (head_sha, commits)
            target_head, commits = log_cache[cache_key]
            if not target_head or not commits:
                continue
            prev_entry = prev_repos.get(repo_name) or {}
            if prev_entry.get("branch") == target_ref and prev_entry.get("target_head") == target_head:
                continue

            tokens = extract_strong_merge_tokens(
                item, repo_name=repo_name, exclusive_decisions=exclusive_decs,
            )
            if not tokens:
                continue
            compiled = [(kind, tok, _compile_token_regex(tok)) for kind, tok in tokens]
            hit_commits: list[dict] = []
            for sha, subject, body in commits:
                hay = f"{subject}\n{body}" if body else subject
                hit = next(((kind, tok) for kind, tok, pat in compiled if pat.search(hay)), None)
                if hit is not None:
                    hit_commits.append({
                        "sha": sha[:12],
                        "subject": subject[:200],
                        "kind": hit[0],
                        "token": hit[1],
                    })
                    if len(hit_commits) >= 10:
                        break
            if not hit_commits:
                continue
            prev_shas = {
                str(c["sha"]) for c in (prev_entry.get("matched_commits") or [])
                if isinstance(c, dict) and c.get("sha")
            }
            hit_shas = {str(c["sha"]) for c in hit_commits if isinstance(c, dict) and c.get("sha")}
            if prev_entry.get("branch") == target_ref and hit_shas <= prev_shas:
                continue
            merged_commits = list(hit_commits)
            seen_c_shas = {c["sha"] for c in merged_commits if c.get("sha")}
            for old_c in (prev_entry.get("matched_commits") or []):
                if isinstance(old_c, dict) and old_c.get("sha") and old_c["sha"] not in seen_c_shas:
                    merged_commits.append(old_c)
                    seen_c_shas.add(old_c["sha"])
                    if len(merged_commits) >= 20:
                        break
            if primary_repo is None:
                primary_repo = repo_name
            repo_updates[repo_name] = {
                "branch": target_ref,
                "target_head": target_head,
                "matched_commits": merged_commits,
            }
            new_hits_flat.extend(c for c in hit_commits if c.get("sha") not in prev_shas)

        if not repo_updates or primary_repo is None:
            continue

        matched += 1
        merged_repos = {**prev_repos, **repo_updates}
        primary = merged_repos[primary_repo]
        record = {
            "matched_commits": primary["matched_commits"],
            "repo": primary_repo,
            "branch": primary["branch"],
            "checked_at": ts,
            "target_head": primary["target_head"],
            "repos": merged_repos,
        }
        if apply:
            def _mark(cur, _rec=record, _ts=ts, _repo=primary_repo, _primary=primary,
                      _updates=repo_updates, _hits=new_hits_flat):
                if cur.get("status") not in RECONCILE_MERGED_STATES:
                    return {"_unchanged": True}
                cur_sd = cur.get("suspected_done")
                cur_repos = (
                    cur_sd.get("repos")
                    if isinstance(cur_sd, dict) and isinstance(cur_sd.get("repos"), dict)
                    else ({str(cur_sd["repo"]): {"branch": cur_sd.get("branch"),
                                                 "target_head": cur_sd.get("target_head"),
                                                 "matched_commits": list(cur_sd.get("matched_commits") or [])}}
                          if isinstance(cur_sd, dict) and cur_sd.get("repo") else {})
                )
                effective_updates: dict[str, dict] = {}
                effective_new_shas: list[str] = []
                for rk, rv in _updates.items():
                    prev_r = cur_repos.get(rk) or {}
                    prev_r_shas = {
                        str(c["sha"]) for c in (prev_r.get("matched_commits") or [])
                        if isinstance(c, dict) and c.get("sha")
                    }
                    rv_shas = {
                        str(c["sha"]) for c in (rv.get("matched_commits") or [])
                        if isinstance(c, dict) and c.get("sha")
                    }
                    if prev_r.get("branch") == rv["branch"] and (
                        prev_r.get("target_head") == rv["target_head"] or rv_shas <= prev_r_shas
                    ):
                        continue
                    effective_updates[rk] = rv
                    effective_new_shas.extend(
                        str(c["sha"]) for c in (rv.get("matched_commits") or [])
                        if isinstance(c, dict) and c.get("sha") and str(c["sha"]) not in prev_r_shas
                    )
                if not effective_updates:
                    return {"_unchanged": True}
                stripped = cur.get("auto_start") is True
                merged_cur = {**cur_repos, **effective_updates}
                cur["suspected_done"] = {**_rec, "repos": merged_cur}
                if stripped:
                    cur["auto_start"] = False
                cur["prep_epoch"] = int(cur.get("prep_epoch") or 0) + 1
                cur["updated_at"] = _ts
                cur["history"].append({
                    "at": _ts,
                    "by": "autopilot:reconcile-merged",
                    "event": "suspected_done",
                    "repo": _repo,
                    "repos": sorted(effective_updates),
                    "branch": _primary["branch"],
                    "target_head": _primary["target_head"][:12],
                    "commits": (effective_new_shas or [c["sha"] for c in _hits])[:5],
                    **({"auto_start_stripped": True} if stripped else {}),
                })
                return {"changed": True, "auto_start_stripped": stripped}

            mres = q.mutate(wi_id, _mark)
            if not mres or not mres.get("changed"):
                continue
        flagged.append({
            "id": wi_id,
            "alias": item.get("_alias"),
            "repo": primary_repo,
            "repos": sorted(repo_updates),
            "branch": primary["branch"],
            "target_head": primary["target_head"][:12],
            "matched_commits": primary["matched_commits"],
        })

    return {
        "dry_run": not apply,
        "scanned": scanned,
        "matched": matched,
        "flagged": flagged,
        "skipped": skipped,
    }
