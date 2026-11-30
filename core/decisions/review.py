"""Review bundle builder for the decision-capture loop.

Pairs unreviewed user turns from the private ledger with their preceding
assistant message, attaches safe dedupe hints against the data store and
loome's docs/decisions/, and audits docs/decisions/ for agent deferrals and
missing verbatim blocks.

Tool-agnostic; Python standard library only.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import ledger as ledger_mod  # noqa: E402

# Short replies cannot be deduped by string match alone (offline spike finding:
# "Yes, fix and re-run" matched two unrelated turns).
MIN_DISTINCTIVE_QUOTE = 20
GENERIC_REPLIES = frozenset({
    "yes", "no", "ok", "okay", "both", "all", "sure", "agreed", "accept",
    "accept all", "go ahead", "yes, go ahead", "yes, fix and re-run",
    "yes, re-run after", "yes, fix and stop", "keep, add allow",
    "可以", "没问题", "好的", "同意", "按建议", "去掉，按建议", "是", "是的",
    "都行", "接受", "两个都接受，记下来", "按建议，四项都同意",
})

DEFERRAL_RE = re.compile(
    r"(?i)\b(deferred|not fixed here|not shipped|by the relayed scope|"
    r"not in this change|to be confirmed)\b"
)
LABELS_RE = re.compile(r"(?m)^Labels:\s*(.+)$")


def norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def is_distinctive_quote(text: str) -> bool:
    n = norm(text)
    return len(n) >= MIN_DISTINCTIVE_QUOTE and n not in GENERIC_REPLIES


def parse_labels_line(body: str) -> dict:
    m = LABELS_RE.search(body[:400])
    if not m:
        return {}
    out: dict = {}
    for part in re.split(r",\s*(?=(?:type|scope|repos)=)", m.group(1)):
        k, sep, v = part.partition("=")
        if not sep:
            continue
        k, v = k.strip().lower(), v.strip()
        if k == "repos":
            out["repos"] = [x.strip() for x in v.split(",") if x.strip()]
        elif k in ("type", "scope"):
            out[k] = v
    return out


def scan_loome_docs(docs_dir: Path) -> dict:
    """Scan `<loome>/docs/decisions/*.md` for sections, agent deferrals, and missing verbatim."""
    sections = []
    deferrals = []
    missing_verbatim = []
    if not docs_dir.is_dir():
        return {"sections": [], "deferrals": [], "missing_verbatim": []}

    for path in sorted(docs_dir.glob("*.md")):
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        cur = None
        for lineno, line in enumerate(lines, 1):
            if line.startswith("## "):
                if cur:
                    sections.append(cur)
                heading = line[3:].strip()
                cur = {
                    "file": path.name,
                    "line": lineno,
                    "heading": heading,
                    "decided_by_agent": "decided by the agent" in heading.lower(),
                    "lines": [],
                }
            elif cur is not None:
                cur["lines"].append(line)
        if cur:
            sections.append(cur)

    for s in sections:
        body = "\n".join(s.pop("lines")).strip()
        s["labels"] = parse_labels_line(body)
        m = re.search(r"(?m)^###\s+用户原话\s*$", body)
        s["has_verbatim"] = bool(m)
        non_verbatim = body[:m.start()] if m else body
        if m:
            raw_v = body[m.end():].strip()
            quotes = [ln.lstrip("> ").strip() for ln in raw_v.splitlines() if ln.strip().startswith(">")]
            s["verbatim_text"] = "\n".join(quotes) if quotes else raw_v
        else:
            s["verbatim_text"] = ""
        s["body_norm"] = norm(body)
        s["verbatim_norm"] = norm(s["verbatim_text"])

        # Flag agent-deferral or unconfirmed phrases outside the user's own verbatim block.
        dm = DEFERRAL_RE.search(non_verbatim)
        if dm:
            excerpt = " ".join(non_verbatim[max(0, dm.start() - 60): dm.end() + 120].split())
            deferrals.append({
                "file": s["file"],
                "line": s["line"],
                "heading": s["heading"],
                "matched_phrase": dm.group(0),
                "excerpt": excerpt,
            })
        if not s["decided_by_agent"] and not s["has_verbatim"]:
            missing_verbatim.append({
                "file": s["file"],
                "line": s["line"],
                "heading": s["heading"],
            })

    return {
        "sections": sections,
        "deferrals": deferrals,
        "missing_verbatim": missing_verbatim,
    }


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


def dedupe_pair(pair: dict, store_decisions: list[dict], doc_sections: list[dict]) -> dict:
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

    # 3. Distinctive quote match against store user_words or loome docs verbatim.
    probe = ut_norm[:60] if len(ut_norm) > 60 else ut_norm
    matches = []
    for rec in store_decisions:
        d = rec.get("data", {})
        uw = norm(d.get("user_words") or d.get("words") or "")
        if uw and (ut_norm in uw or probe in uw):
            matches.append({"target": "store", "ref": rec.get("number") or rec.get("alias") or rec["id"],
                            "title": d.get("title", "")})
    for s in doc_sections:
        vn = s.get("verbatim_norm") or ""
        if vn and (ut_norm in vn or probe in vn):
            matches.append({"target": "loome-doc", "ref": f"{s['file']}:{s['line']}",
                            "heading": s["heading"]})
    if matches:
        return {"status": "likely_recorded", "reason": "verbatim_substring_match", "matches": matches[:5]}
    return {"status": "unmatched", "reason": "no_exact_match", "matches": []}


def find_loome_repo(explicit: Path | None = None, cwd: Path | None = None) -> Path | None:
    if explicit is not None:
        return explicit.expanduser().resolve()
    start = (cwd or Path.cwd()).resolve()
    for candidate in (start, *start.parents):
        if (candidate / "docs" / "decisions").is_dir() and (candidate / "install" / "loome.py").is_file():
            return candidate
    return None


def build_review(state_root: Path, *, db_path: Path | None = None, loome_repo: Path | None = None,
                 include_all_scopes: bool = False,
                 retention_days: int = ledger_mod.RETENTION_DAYS) -> dict:
    prune_res = ledger_mod.prune(state_root, retention_days=retention_days)
    entries = ledger_mod.read_entries(state_root, max_age_days=retention_days)
    cursor = ledger_mod.load_cursor(state_root)
    reviewed = set(cursor["reviewed_ids"])
    pairs = ledger_mod.pair_turns(entries, reviewed_ids=reviewed, include_all_scopes=include_all_scopes)

    store_decisions = _load_store_decisions(db_path)
    repo = find_loome_repo(loome_repo)
    doc_scan = scan_loome_docs(repo / "docs" / "decisions") if repo else {
        "sections": [], "deferrals": [], "missing_verbatim": []
    }

    enriched = []
    for pair in pairs:
        hint = dedupe_pair(pair, store_decisions, doc_scan["sections"])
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
            "loome_doc_sections_checked": len(doc_scan["sections"]),
            "metrics": {**metrics, "precision": precision, "in_session_capture_rate": capture_rate},
        },
        "doc_audit": {
            "loome_repo": str(repo) if repo else None,
            "deferrals": doc_scan["deferrals"],
            "missing_verbatim": doc_scan["missing_verbatim"],
        },
        "pending_pairs": enriched,
    }


def format_markdown(review: dict) -> str:
    st = review["stats"]
    lines = [
        "# Pending decision review",
        "",
        f"- Pending user turns: **{st['pending_turns']}** (retention: {st['retention_days']} days, pruned: {st['pruned_expired']})",
        f"- Checked against: {st['store_decisions_checked']} store decision(s), {st['loome_doc_sections_checked']} loome decision section(s)",
        "",
    ]
    da = review["doc_audit"]
    if da["deferrals"]:
        lines.append(f"## 1. Doc audit: agent deferrals / unconfirmed ({len(da['deferrals'])})")
        for i, item in enumerate(da["deferrals"], 1):
            lines.append(f"{i}. `{item['file']}:{item['line']}` **{item['heading']}** — `{item['matched_phrase']}`: {item['excerpt']}")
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
        lines.append(f"## 3. Doc audit: non-agent sections missing 用户原话 ({len(da['missing_verbatim'])})")
        for i, item in enumerate(da["missing_verbatim"], 1):
            lines.append(f"{i}. `{item['file']}:{item['line']}` **{item['heading']}**")
        lines.append("")
    return "\n".join(lines)
