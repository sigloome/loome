"""Review bundle builder for the decision-capture loop.

Pairs unreviewed user turns from the private ledger with their preceding
assistant message, attaches safe dedupe hints against the data store, and
audits loome's own decision records (project `loome`) for agent deferrals and
missing `user_words`.

Tool-agnostic; Python standard library only.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import ledger as ledger_mod  # noqa: E402

# Short replies cannot be deduped by string match alone (offline spike finding:
# "Yes, fix and re-run" matched two unrelated turns).
MIN_DISTINCTIVE_QUOTE = 20
LOOME_PROJECT = "loome"


def norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def is_distinctive_quote(text: str) -> bool:
    return len(norm(text)) >= MIN_DISTINCTIVE_QUOTE


def _quote_values(value: object) -> Iterator[str]:
    """Read legacy quote containers without matching their keys or joining separate replies."""
    if isinstance(value, str):
        if value.strip():
            yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _quote_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _quote_values(item)


def audit_loome_decisions(store_decisions: list[dict]) -> dict:
    """Audit decided decision records of project `loome` by structural metadata.

    Every record appears in at most one list. `deferrals` holds each agent-decided
    record (`decided_by` starts with `agent:`) for the reviewing-decisions model to
    inspect for unapproved agent deferrals or unconfirmed choices (DC-3);
    `missing_verbatim` holds each non-agent record without `user_words`.
    """
    deferrals = []
    missing_verbatim = []
    checked = 0
    for rec in store_decisions:
        d = rec.get("data", {})
        if (d.get("project") != LOOME_PROJECT or d.get("status", "decided") != "decided"
                or rec.get("superseded_by")):
            continue
        checked += 1
        ref = rec.get("number") or rec.get("alias") or rec["id"]
        title = d.get("legacy_heading") or d.get("title") or ""
        text = "\n".join(str(d[k]) for k in ("question", "recommendation", "decision") if d.get(k))
        by_agent = str(d.get("decided_by") or "").startswith("agent:")
        if by_agent:
            excerpt = " ".join(text.split())[:200]
            deferrals.append({"ref": ref, "heading": title, "reason": "agent_decided", "excerpt": excerpt})
        elif not any(_quote_values(d.get("user_words"))):
            missing_verbatim.append({"ref": ref, "heading": title})
    return {"checked": checked, "deferrals": deferrals, "missing_verbatim": missing_verbatim}


def _load_store_decisions(db_path: Path | None) -> list[dict]:
    if db_path is None or not db_path.is_file():
        return []
    store_dir = LOOME_ROOT / "core" / "store"
    if str(store_dir) not in sys.path:
        sys.path.insert(0, str(store_dir))
    import loome_data  # noqa: PLC0415
    import ops  # noqa: PLC0415
    try:
        mod = loome_data.load_adapter()
    except loome_data.UsageError:
        return []
    db = mod.open_store(db_path, readonly=True)
    with db.tx(dry_run=True):
        return ops.query(db, kind="decision", include_superseded=True)


def dedupe_pair(pair: dict, store_decisions: list[dict]) -> dict:
    """Attach a conservative dedupe hint to one paired turn."""
    lid = pair["ledger_id"]
    tid = pair.get("turn_id") or ""
    sid = pair.get("session_id") or ""
    ut = pair.get("user_text") or ""
    ut_norm = norm(ut)

    # 1. Exact provenance match in store (highest confidence).
    src_hits = []
    for rec in store_decisions:
        src = rec.get("data", {}).get("source")
        if not isinstance(src, dict):
            continue
        ids = set(src.get("ledger_ids") or [])
        if src.get("ledger_id"):
            ids.add(src["ledger_id"])
        if lid in ids or (tid and sid and src.get("turn_id") == tid and src.get("session_id") == sid):
            src_hits.append(rec.get("number") or rec.get("alias") or rec["id"])
    if src_hits:
        return {"status": "already_recorded", "reason": "source_id_match", "matches": src_hits}

    # 2. Short/generic replies must never be auto-dismissed by substring alone.
    if not is_distinctive_quote(ut):
        return {
            "status": "needs_context_review",
            "reason": "short_reply_requires_question_match",
            "matches": [],
        }

    # 3. Distinctive quote match against store user_words.
    probe = ut_norm[:60] if len(ut_norm) > 60 else ut_norm
    matches = []
    for rec in store_decisions:
        d = rec.get("data", {})
        quotes = _quote_values(d.get("user_words") or d.get("words"))
        if any(probe in norm(quote) for quote in quotes):
            matches.append({"target": "store", "ref": rec.get("number") or rec.get("alias") or rec["id"],
                            "title": d.get("title", "")})
    if matches:
        return {"status": "likely_recorded", "reason": "verbatim_substring_match", "matches": matches[:5]}
    return {"status": "unmatched", "reason": "no_exact_match", "matches": []}


def build_review(state_root: Path, *, db_path: Path | None = None,
                 include_all_scopes: bool = False,
                 retention_days: int = ledger_mod.RETENTION_DAYS) -> dict:
    prune_res = ledger_mod.prune(state_root, retention_days=retention_days)
    entries = ledger_mod.read_entries(state_root, max_age_days=retention_days)
    cursor = ledger_mod.load_cursor(state_root)
    reviewed = set(cursor["reviewed_ids"])
    pairs = ledger_mod.pair_turns(entries, reviewed_ids=reviewed, include_all_scopes=include_all_scopes)

    store_decisions = _load_store_decisions(db_path)
    audit = audit_loome_decisions(store_decisions)

    enriched = []
    for pair in pairs:
        hint = dedupe_pair(pair, store_decisions)
        enriched.append({**pair, "dedupe": hint})

    metrics = ledger_mod.load_metrics(state_root)
    precision = (round(metrics["accepted"] / metrics["proposed"], 3)
                 if metrics["proposed"] > 0 else None)
    denom = metrics["accepted"] + metrics["already_recorded_in_session"]
    capture_rate = (round(metrics["already_recorded_in_session"] / denom, 3)
                    if denom > 0 else None)

    return {
        "stats": {
            "pending_turns": len(enriched),
            "pruned_expired": prune_res["dropped"],
            "retention_days": retention_days,
            "store_decisions_checked": len(store_decisions),
            "loome_decisions_checked": audit["checked"],
            "metrics": {**metrics, "precision": precision, "in_session_capture_rate": capture_rate},
        },
        "doc_audit": {
            "deferrals": audit["deferrals"],
            "missing_verbatim": audit["missing_verbatim"],
        },
        "pending_pairs": enriched,
    }


def format_markdown(review: dict) -> str:
    st = review["stats"]
    lines = [
        "# Pending decision review",
        "",
        f"- Pending user turns: **{st['pending_turns']}** (retention: {st['retention_days']} days, pruned: {st['pruned_expired']})",
        f"- Checked against: {st['store_decisions_checked']} store decision(s), {st['loome_decisions_checked']} loome decision record(s)",
        "",
    ]
    da = review["doc_audit"]
    if da["deferrals"]:
        lines.append(f"## 1. Audit: agent-decided loome decisions ({len(da['deferrals'])})")
        for i, item in enumerate(da["deferrals"], 1):
            lines.append(f"{i}. `{item['ref']}` **{item['heading']}** ({item['reason']}): {item['excerpt']}")
        lines.append("")
    if review["pending_pairs"]:
        lines.append(f"## 2. Unreviewed user turns ({len(review['pending_pairs'])})")
        for i, p in enumerate(review["pending_pairs"], 1):
            q = " ".join((p.get("prev_assistant") or "").split())[-240:]
            u = " ".join((p.get("user_text") or "").split())[:240]
            lines.append(f"{i}. `{p['ledger_id']}` ({p['ts'][:16]}, {p['repo_kind']}:{p.get('repo') or '-'}, dedupe={p['dedupe']['status']})")
            if q:
                lines.append(f"   - Question/context: …{q}")
            lines.append(f"   - User exact: `{u}`")
        lines.append("")
    if da["missing_verbatim"]:
        lines.append(f"## 3. Audit: non-agent loome decisions missing 用户原话 ({len(da['missing_verbatim'])})")
        for i, item in enumerate(da["missing_verbatim"], 1):
            lines.append(f"{i}. `{item['ref']}` **{item['heading']}**")
        lines.append("")
    return "\n".join(lines)
