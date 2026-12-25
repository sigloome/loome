"""Derived checks (the `check` store kind): add, lifecycle, selection, counts and MC verification.

Implements docs/design/automatic-feedback-chain.md §4.2, §4.3, §8 (MC-1..MC-6) and §11 (Q1-Q3).
Python standard library only; names no host tool.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import tempfile
from pathlib import Path

_STORE_DIR = Path(__file__).resolve().parent.parent / "store"
if str(_STORE_DIR) not in sys.path:
    sys.path.append(str(_STORE_DIR))
import model as store_model  # noqa: E402
from data import DataError, label, numbers
import findings as findings_mod
import pipeline as pipeline_mod
import testing

_STORE_DIR = Path(__file__).resolve().parent.parent / "store"
if str(_STORE_DIR) not in sys.path:
    sys.path.append(str(_STORE_DIR))
import model as store_model  # noqa: E402

KINDS = ("test", "guard", "rubric")
LEVELS = ("must-fix", "suggestion")
VERIFY_MODES = ("agent", "manual")  # rubric checks: who verifies (agent by default)
WHEN_CODES = ("P", "D", "R", "M", "V", "C", "S")
STATUSES = ("draft", "active", "suspect", "retired")
ALLOWED_TRANSITIONS = {
    "draft": ("active", "retired"),
    "active": ("suspect", "retired"),
    "suspect": ("active", "retired"),
    "retired": (),
}
PRIVATE_SOURCE_KINDS = ("feedback", "note")

PROBATION_MIN_HITS = 10
PROBATION_IGNORED_RATIO = 0.10
PROBATION_UNUSED_DAYS = 90

SENSITIVE_GUARD_TARGETS = ("permissions", "hooks", "always-on-rules")
_SENSITIVE_IMPL_TOKENS = (
    "permissions.json",
    "core/hooks/",
    "core/rules/",
    "core/router.md",
    "core/environments/",
    "hooks.json",
    "always-on",
)
_AC_REF_RE = re.compile(r"^(.+)\.(AC\d+)$", re.I)


class ChecksError(ValueError):
    def __init__(self, message: str, code: str = "invalid", **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(ts: str | None) -> dt.datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    s = ts.strip()
    if len(s) == 10 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        s = s + "T00:00:00+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _after_since(ts: str | None, since: str | None) -> bool:
    """True when `ts` is on/after `since` (or when either is missing/unparseable)."""
    if not since:
        return True
    since_dt = _parse_iso(since)
    ts_dt = _parse_iso(ts)
    if since_dt is None or ts_dt is None:
        return True
    return ts_dt >= since_dt


def _record_created_at(rec: dict) -> str | None:
    """Best creation date on record data without falling back to mutable updated_at."""
    d = rec.get("data") or {}
    for key in ("created_at", "decided_at", "date"):
        val = d.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _parse_derived_ref(ref: str) -> tuple[str, str, str | None]:
    """Return (ref_type, base_ref, criterion_or_none)."""
    s = ref.strip()
    if s.startswith("fp:"):
        return "signal_group", s, None
    m = _AC_REF_RE.match(s)
    if m:
        return "criterion", m.group(1), m.group(2).upper()
    return "record", s, None


def _parse_scope(scope: str) -> tuple[str, str]:
    repo, _branch, glob = store_model.parse_scope(scope)
    if ":" not in scope or not repo or not glob:
        raise ChecksError(f"scope {scope!r} must be <repo>:<path glob>", "usage")
    return repo, glob


def _normalize_glob(glob: str) -> str:
    g = glob.strip()
    while g.startswith("./"):
        g = g[2:]
    while "//" in g:
        g = g.replace("//", "/")
    while "**/**" in g:
        g = g.replace("**/**", "**")
    return g


def _is_whole_repo_glob(glob: str) -> bool:
    g = _normalize_glob(glob)
    return g in ("", "*", "**", "**/*")


def _glob_subsumes(parent: str, child: str) -> bool:
    """Sound conservative check: True only when every path matched by `child` is also matched by `parent`."""
    p = _normalize_glob(parent)
    c = _normalize_glob(child)
    if _is_whole_repo_glob(p) or p == c:
        return True
    if not any(ch in c for ch in "*?"):
        return bool(testing.glob_re(p).match(c))
    # `dir/**` or `dir/**/*` covers any pattern anchored inside `dir/`.
    for suffix in ("/**", "/**/*"):
        if p.endswith(suffix):
            prefix = p[:-len(suffix)]
            if not any(ch in prefix for ch in "*?"):
                anchor = prefix + "/"
                if c.startswith(anchor):
                    return True
    return False


def _scope_wider(check_scopes: list[str], upstream_scopes: list[str]) -> bool:
    """True when any scope in `check_scopes` is not subsumed by `upstream_scopes` (CD-3)."""
    if not upstream_scopes or not check_scopes:
        return False
    up_by_repo: dict[str, list[str]] = {}
    for s in upstream_scopes:
        if not isinstance(s, str) or ":" not in s:
            continue
        r, _b, g = store_model.parse_scope(s)
        if r and g:
            up_by_repo.setdefault(r, []).append(g)
    if not up_by_repo:
        return False
    for s in check_scopes:
        if not isinstance(s, str) or ":" not in s:
            continue
        r, _b, g = store_model.parse_scope(s)
        if not r:
            continue
        up_globs = up_by_repo.get(r)
        if not up_globs:
            return True
        if not any(_glob_subsumes(ug, g) for ug in up_globs):
            return True
    return False


def requires_person_approval(
    check_kind: str,
    scopes: list[str],
    upstream_recs: list[dict],
    *,
    impl=None,
    guard_target: str | None = None,
    person_approval_enabled: bool = True,
) -> tuple[bool, list[str]]:
    """Determine whether `draft -> active` requires a person's approval (§4.3, Q3)."""
    if not person_approval_enabled:
        return False, []
    reasons: list[str] = []
    if check_kind == "guard":
        if guard_target in SENSITIVE_GUARD_TARGETS:
            reasons.append(f"guard targets shared configuration ({guard_target})")
        else:
            impl_text = (impl if isinstance(impl, str) else json.dumps(impl, ensure_ascii=False)) if impl else ""
            scope_text = " ".join(scopes or [])
            low = f"{impl_text} {scope_text}".lower()
            if any(tok in low for tok in _SENSITIVE_IMPL_TOKENS):
                reasons.append("guard touches permissions, hooks or always-on rules")
    repos: list[str] = []
    for s in scopes or []:
        if not isinstance(s, str) or ":" not in s:
            continue
        r, _b, g = store_model.parse_scope(s)
        if not r:
            continue
        if r not in repos:
            repos.append(r)
        if r == "loome" and "scope covers loome itself" not in reasons:
            reasons.append("scope covers loome itself")
        if _is_whole_repo_glob(g):
            msg = f"scope covers whole repo ({r})"
            if msg not in reasons:
                reasons.append(msg)
    if len(repos) > 1:
        reasons.append(f"scope covers several repos ({', '.join(repos)})")
    upstream_scopes: list[str] = []
    for rec in upstream_recs:
        data = rec.get("data") or {}
        if rec.get("kind") == "decision" and data.get("scope") == "loome":
            if "derived from loome-scoped decision" not in reasons:
                reasons.append("derived from loome-scoped decision")
        for s in data.get("scopes") or []:
            if isinstance(s, str) and s not in upstream_scopes:
                upstream_scopes.append(s)
    if _scope_wider(scopes or [], upstream_scopes):
        reasons.append("scope is wider than upstream source")
    return bool(reasons), reasons


def _effective_mode(pipe_status: dict, alias: str) -> tuple[str, bool, bool]:
    """Return (effective_mode, on_probation, enforced) for one check alias (§3.3)."""
    stage_mode = pipe_status["stages"]["checks"]["mode"]
    rs_mode = pipe_status["stages"]["review_selection"]["mode"]
    mc_mode = pipe_status["stages"]["merge_check"]["mode"]
    rank = pipeline_mod.MODE_RANK
    per_check = None
    for k, v in (pipe_status.get("checks") or {}).items():
        if k.upper() == alias.upper():
            per_check = v
            break
    eff = per_check["mode"] if isinstance(per_check, dict) and per_check.get("mode") in rank else stage_mode
    if rank[eff] > rank[stage_mode]:
        eff = stage_mode
    on_probation = bool(per_check is not None and rank[eff] < rank[stage_mode])
    enforced = eff == "enforce" and rs_mode == "enforce" and mc_mode == "enforce"
    return eff, on_probation, enforced


def _manual_ok(entry: dict) -> bool:
    """MC-6 exemption: `no_check_reason`, `manual` with a stated reason, or an agent-verified item with evidence."""
    if entry.get("no_check_reason"):
        return True
    m = entry.get("manual")
    reason = entry.get("manual_reason") or (m if isinstance(m, str) else "")
    if m and isinstance(reason, str) and reason.strip():
        return True
    return bool(entry.get("verify") == "agent" and entry.get("evidence"))


def _short(rec: dict) -> dict:
    d = rec.get("data") or {}
    out = {
        **numbers(rec),
        "id": rec["id"],
        "alias": rec["alias"],
        "status": d.get("status"),
        "kind": d.get("kind"),
        "title": d.get("title"),
        "statement": d.get("statement"),
        "level": d.get("level"),
        "derived_from": d.get("derived_from", []),
        "scopes": d.get("scopes", []),
    }
    if d.get("kind") == "rubric":
        out["verify"] = d.get("verify") or "agent"  # checks made before the field default to agent
    for k in ("manual_reason", "when", "impl", "oracle_evidence", "counts", "needs_person_approval",
              "person_approval_reasons", "approved_by", "retired_reason", "suspect_reasons"):
        if d.get(k) not in (None, [], ""):
            out[k] = d[k]
    return out


def _check_ident_keys(rec: dict) -> set[str]:
    """All uppercase identifiers (id, alias, legacy numbers) that name `rec`."""
    keys = {rec["id"].upper(), rec["alias"].upper()}
    for leg in (rec.get("data") or {}).get("legacy") or []:
        if isinstance(leg, str) and leg:
            keys.add(leg.upper())
            short = leg.rsplit("/", 1)[-1]
            if short:
                keys.add(short.upper())
    return keys


def _scopes_overlap(a: list[str], b: list[str]) -> bool:
    for sa in a or ():
        if not isinstance(sa, str) or ":" not in sa:
            continue
        ra, _ba, ga = store_model.parse_scope(sa)
        if not ra:
            continue
        for sb in b or ():
            if not isinstance(sb, str) or ":" not in sb:
                continue
            rb, _bb, gb = store_model.parse_scope(sb)
            if ra != rb:
                continue
            if ga == gb or _is_whole_repo_glob(ga) or _is_whole_repo_glob(gb):
                return True
            sample_a = ga.replace("**", "a/b").replace("*", "x").replace("?", "x")
            sample_b = gb.replace("**", "a/b").replace("*", "x").replace("?", "x")
            if testing.glob_re(gb).match(sample_a) or testing.glob_re(ga).match(sample_b):
                return True
    return False


def _default_counts(counts: dict | None = None) -> dict:
    c = dict(counts or {})
    return {
        "hit": int(c.get("hit") or 0),
        "acted": int(c.get("acted") or 0),
        "ignored": int(c.get("ignored") or 0),
        "last_hit": c.get("last_hit"),
        "last_selected": c.get("last_selected"),
    }


def _parse_json_or_text(value: str | None):
    if value is None:
        return None
    s = value.strip()
    if not s:
        return None
    if s.startswith("@"):
        p = Path(s[1:]).expanduser()
        if p.is_symlink():
            raise ChecksError(f"{p}: refusing to read symlink", "invalid")
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ChecksError(f"cannot read JSON from {p}: {exc}", "usage") from exc
    if s[0] in "{[":
        try:
            return json.loads(s)
        except ValueError as exc:
            raise ChecksError(f"invalid JSON value: {exc}", "usage") from exc
    return s


def _upstream_link_signatures(up: dict) -> list[str]:
    """Stable signatures of lifecycle-relevant links on an upstream record."""
    links = up.get("links") or {}
    sigs: set[str] = set()
    for edge in links.get("in", []):
        rel, src = edge.get("rel"), edge.get("src")
        if rel in ("supersedes", "revises", "conflicts_with") and src:
            sigs.add(f"in:{rel}:{src}")
    for edge in links.get("out", []):
        rel, dst = edge.get("rel"), edge.get("dst")
        if rel == "conflicts_with" and dst:
            sigs.add(f"out:{rel}:{dst}")
    return sorted(sigs)


# -- commands ----------------------------------------------------------------


def add(
    conf,
    db,
    *,
    kind: str,
    title: str,
    statement: str,
    derived_from: list[str],
    level: str = "must-fix",
    when: list[str] | None = None,
    scopes: list[str] | None = None,
    impl=None,
    oracle_evidence=None,
    guard_target: str | None = None,
    project: str | None = None,
    verify: str | None = None,
    manual_reason: str | None = None,
) -> dict:
    """Create a `draft` check record, capture upstream `source_rev`/`source_links`, and link `derived_from`."""
    if kind not in KINDS:
        raise ChecksError(f"kind must be one of {', '.join(KINDS)}", "usage")
    if level not in LEVELS:
        raise ChecksError(f"level must be one of {', '.join(LEVELS)}", "usage")
    if not title or not title.strip():
        raise ChecksError("title must be non-empty", "usage")
    if not statement or not statement.strip():
        raise ChecksError("statement must be non-empty", "usage")
    if not derived_from:
        raise ChecksError("derived_from needs at least one upstream reference", "usage")
    if verify is not None and verify not in VERIFY_MODES:
        raise ChecksError(f"verify must be one of {', '.join(VERIFY_MODES)}", "usage")
    if (verify or manual_reason) and kind != "rubric":
        raise ChecksError("--verify and --manual-reason apply to rubric checks only", "usage")
    if verify == "manual" and not (manual_reason and manual_reason.strip()):
        raise ChecksError("--verify manual needs --manual-reason: why an agent cannot verify it", "usage")
    if manual_reason and verify != "manual":
        raise ChecksError("--manual-reason applies only with --verify manual", "usage")
    if guard_target and guard_target not in (*SENSITIVE_GUARD_TARGETS, "lint", "other"):
        raise ChecksError(f"unknown guard_target {guard_target!r}", "usage")

    db.ensure()
    resolved_refs: list[str] = []
    upstream_recs: list[dict] = []
    source_rev: dict[str, str] = {}
    source_links: dict[str, list[str]] = {}
    inherited_scopes: list[str] = []

    for raw in derived_from:
        rtype, base, crit = _parse_derived_ref(raw)
        if rtype == "signal_group":
            if len(base) <= 3:
                raise ChecksError(f"invalid signal group ref {raw!r}", "usage")
            if base not in resolved_refs:
                resolved_refs.append(base)
            continue
        rec = db.get(base)
        if rec["kind"] in PRIVATE_SOURCE_KINDS or (
            rec["kind"] == "work_item" and (rec.get("data") or {}).get("visibility") != "shared"
        ):
            raise ChecksError(
                f"{label(rec)} is a private {rec['kind']} record and cannot be a shared check source (§4.2)",
                "invalid",
            )
        if rec["kind"] == "decision" and rec["data"].get("scope") == "person":
            raise ChecksError(
                f"{label(rec)} has scope='person' and cannot be a check source (§4.2)",
                "invalid",
            )
        if rtype == "criterion" and rec["kind"] != "work_item":
            raise ChecksError(
                f"{raw!r}: acceptance criterion reference must name a work item",
                "usage",
            )
        norm_ref = f"{rec['alias']}.{crit}" if rtype == "criterion" else rec["alias"]
        if norm_ref not in resolved_refs:
            resolved_refs.append(norm_ref)
        if not any(u["id"] == rec["id"] for u in upstream_recs):
            upstream_recs.append(rec)
        source_rev[rec["id"]] = rec["head"]
        source_links[rec["id"]] = _upstream_link_signatures(rec)
        for s in rec["data"].get("scopes") or []:
            if isinstance(s, str) and s not in inherited_scopes:
                inherited_scopes.append(s)

    final_scopes = list(dict.fromkeys(scopes)) if scopes else inherited_scopes
    for s in final_scopes:
        _parse_scope(s)

    pipe = pipeline_mod.status(conf)
    pa_enabled = bool(pipe["person_approval"]["value"])
    needs_pa, pa_reasons = requires_person_approval(
        kind, final_scopes, upstream_recs,
        impl=impl, guard_target=guard_target, person_approval_enabled=pa_enabled,
    )

    # CD-6: search existing non-retired checks in overlapping scopes for near-duplicates.
    similar = []
    if final_scopes:
        for existing in db.q(kind="check"):
            if existing["data"].get("status") == "retired":
                continue
            if _scopes_overlap(final_scopes, existing["data"].get("scopes") or []):
                similar.append({
                    **numbers(existing),
                    "alias": existing["alias"],
                    "status": existing["data"].get("status"),
                    "kind": existing["data"].get("kind"),
                    "title": existing["data"].get("title"),
                })

    data: dict = {
        "title": title.strip(),
        "kind": kind,
        "statement": statement.strip(),
        "level": level,
        "status": "draft",
        "derived_from": resolved_refs,
        "source_rev": source_rev,
        "source_links": source_links,
        "scopes": final_scopes,
        "counts": _default_counts(),
        "needs_person_approval": needs_pa,
        "person_approval_reasons": pa_reasons,
        "created_at": now(),
    }
    proj = project or getattr(conf, "project", None)
    if proj:
        data["project"] = proj
    if when:
        data["when"] = list(dict.fromkeys(when))
    if impl is not None:
        data["impl"] = impl
    if oracle_evidence is not None:
        data["oracle_evidence"] = oracle_evidence
    if guard_target:
        data["guard_target"] = guard_target
    if kind == "rubric":
        data["verify"] = verify or "agent"
        if verify == "manual":
            data["manual_reason"] = manual_reason.strip()

    rec = db.add("check", data)["record"]
    for u in upstream_recs:
        db.link(rec["id"], "derived_from", u["id"])

    out = _short(rec)
    out["source_rev"] = source_rev
    if similar:
        out["similar_checks"] = similar
    return out


def _refresh_upstream_snapshots(db, derived_from: list[str]) -> tuple[dict[str, str], dict[str, list[str]], list[dict]]:
    revs: dict[str, str] = {}
    links: dict[str, list[str]] = {}
    recs: list[dict] = []
    for raw in derived_from or []:
        rtype, base, _ = _parse_derived_ref(raw)
        if rtype == "signal_group":
            continue
        try:
            rec = db.get(base)
        except DataError as exc:
            if exc.code == "not_found":
                continue
            raise
        revs[rec["id"]] = rec["head"]
        links[rec["id"]] = _upstream_link_signatures(rec)
        if not any(u["id"] == rec["id"] for u in recs):
            recs.append(rec)
    return revs, links, recs


def transition(
    conf,
    db,
    ref: str,
    to_status: str,
    *,
    approved_by: str | None = None,
    approval_words: str | None = None,
    oracle_evidence=None,
    reason: str | None = None,
) -> dict:
    """Apply a judged lifecycle transition (§4.3): draft->active|retired, suspect->active|retired, active->suspect|retired."""
    if to_status not in STATUSES:
        raise ChecksError(f"status must be one of {', '.join(STATUSES)}", "usage")
    rec = db.get(ref)
    if rec["kind"] != "check":
        raise ChecksError(f"{ref} is a {rec['kind']}, not a check", "usage")
    d = dict(rec["data"])
    cur = d.get("status", "draft")
    if to_status not in ALLOWED_TRANSITIONS.get(cur, ()):
        raise ChecksError(f"{label(rec)} cannot transition from {cur!r} to {to_status!r}", "state")

    changes: dict = {"status": to_status}
    if oracle_evidence is not None:
        changes["oracle_evidence"] = oracle_evidence
        d["oracle_evidence"] = oracle_evidence

    if to_status == "active":
        if not approved_by or not approved_by.strip():
            raise ChecksError(f"moving a {cur} check to active requires --approved-by (reviewer or person)", "gate")
        if cur == "draft" and not d.get("oracle_evidence"):
            raise ChecksError("activating a draft check requires oracle_evidence (CD-4)", "gate")
        revs, slinks, upstream_recs = _refresh_upstream_snapshots(db, d.get("derived_from") or [])
        pipe = pipeline_mod.status(conf)
        needs_pa, pa_reasons = requires_person_approval(
            d.get("kind", ""),
            d.get("scopes") or [],
            upstream_recs,
            impl=d.get("impl"),
            guard_target=d.get("guard_target"),
            person_approval_enabled=bool(pipe["person_approval"]["value"]),
        )
        changes["needs_person_approval"] = needs_pa
        changes["person_approval_reasons"] = pa_reasons
        existing_words = d.get("approval_words") if cur == "suspect" else None
        effective_words = (approval_words.strip() if approval_words and approval_words.strip() else existing_words)
        if needs_pa and not effective_words:
            raise ChecksError(
                "this check requires a person's approval (--approval-words): " + "; ".join(pa_reasons),
                "gate",
            )
        changes["approved_by"] = approved_by.strip()
        if approval_words and approval_words.strip():
            changes["approval_words"] = approval_words.strip()
        if revs:
            changes["source_rev"] = revs
        changes["source_links"] = slinks
        if cur == "draft" and not d.get("activated_at"):
            changes["activated_at"] = now()
        changes["suspect_reasons"] = []
    elif to_status == "retired":
        if not reason or not reason.strip():
            raise ChecksError("retiring a check requires --reason", "usage")
        changes["retired_reason"] = reason.strip()
        changes["suspect_reasons"] = []
    elif to_status == "suspect":
        if reason and reason.strip():
            changes["suspect_reasons"] = [reason.strip()]

    updated = db.update(rec["id"], changes, expect_rev=rec["rev"])["record"]
    return _short(updated)


def _friendly_ref(db, ident: str) -> str:
    try:
        return label(db.get(ident))
    except DataError:
        return ident


def _upstream_suspect_reasons(db, rec: dict) -> tuple[list[str], list[str]]:
    """Return (suspect_reasons, orphan_reasons) for a check's upstreams."""
    d = rec["data"]
    source_rev = d.get("source_rev") or {}
    source_links = d.get("source_links") or {}
    suspect: list[str] = []
    orphans: list[str] = []

    for raw in d.get("derived_from") or []:
        rtype, base, _ = _parse_derived_ref(raw)
        if rtype == "signal_group":
            continue
        try:
            up = db.get(base)
        except DataError as exc:
            if exc.code == "not_found":
                orphans.append(f"upstream {raw} not found")
                continue
            raise
        up_status = up["data"].get("status")
        if (up["kind"] == "decision" and up_status == "rejected") or (
            up["kind"] == "work_item" and up_status in ("cancelled", "declined", "duplicate")
        ):
            orphans.append(f"upstream {label(up)} is {up_status}")

        acknowledged = set(source_links.get(up["id"]) or [])
        for sig in _upstream_link_signatures(up):
            if sig in acknowledged:
                continue
            direction, rel, other_id = sig.split(":", 2)
            other_label = _friendly_ref(db, other_id)
            if direction == "in" and rel == "supersedes":
                msg = f"upstream {label(up)} superseded by {other_label}"
            elif direction == "in" and rel == "revises":
                msg = f"upstream {label(up)} revised by {other_label}"
            else:
                msg = f"upstream {label(up)} conflicts_with {other_label}"
            if msg not in suspect:
                suspect.append(msg)

        expected_head = source_rev.get(up["id"])
        if expected_head and up["head"] != expected_head:
            suspect.append(f"upstream {label(up)} revision changed ({expected_head[:8]} -> {up['head'][:8]})")
    return suspect, orphans


def evaluate_probation(rec: dict, *, now_dt: dt.datetime | None = None) -> dict | None:
    """Return a probation proposal dict if the active check breaches Q1 thresholds, else None."""
    d = rec["data"]
    if d.get("status") != "active":
        return None
    counts = _default_counts(d.get("counts"))
    hit = counts["hit"]
    ignored = counts["ignored"]
    reasons: list[dict] = []

    if hit >= PROBATION_MIN_HITS and (ignored / hit) > PROBATION_IGNORED_RATIO:
        reasons.append({
            "kind": "ignored_rate",
            "hit": hit,
            "ignored": ignored,
            "rate": round(ignored / hit, 4),
            "threshold": PROBATION_IGNORED_RATIO,
        })

    ref_now = now_dt or dt.datetime.now(dt.timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=dt.timezone.utc)
    # Use behavioral timestamps (last_selected / last_hit) so passing runs count as use;
    # fall back to activated_at / created_at (never mutable updated_at unless none exist).
    use_times = [t for t in (_parse_iso(counts.get("last_selected")), _parse_iso(counts.get("last_hit"))) if t is not None]
    if use_times:
        last_used = max(use_times)
    else:
        last_used = (
            _parse_iso(d.get("activated_at"))
            or _parse_iso(d.get("created_at"))
            or _parse_iso(rec.get("updated_at"))
        )
    if last_used is not None:
        days = (ref_now - last_used).total_seconds() / 86400.0
        if days >= PROBATION_UNUSED_DAYS:
            reasons.append({
                "kind": "unused",
                "last_used": last_used.isoformat(timespec="seconds").replace("+00:00", "Z"),
                "days_unused": int(days),
                "threshold_days": PROBATION_UNUSED_DAYS,
            })

    if not reasons:
        return None
    return {
        **numbers(rec),
        "id": rec["id"],
        "alias": rec["alias"],
        "title": d.get("title"),
        "reasons": reasons,
        "proposed_action": "lower per-check mode, rewrite, or retire (requires person confirmation)",
    }


_MECHANICAL_SUSPECT_RE = re.compile(
    r"^upstream .+ (?:superseded by |revised by |conflicts_with |revision changed \()"
)


def _is_mechanical_suspect(rec: dict) -> bool:
    """True when existing suspect_reasons is non-empty and every entry matches a mechanical upstream pattern."""
    reasons = rec["data"].get("suspect_reasons") or []
    return bool(reasons) and all(isinstance(r, str) and bool(_MECHANICAL_SUSPECT_RE.match(r)) for r in reasons)


def _has_live_matching_upstream(db, rec: dict) -> bool:
    """True when at least one live non-signal_group upstream matches its recorded source_rev."""
    d = rec["data"]
    source_rev = d.get("source_rev") or {}
    for raw in d.get("derived_from") or []:
        rtype, base, _ = _parse_derived_ref(raw)
        if rtype == "signal_group":
            continue
        try:
            up = db.get(base)
        except DataError as exc:
            if exc.code == "not_found":
                continue
            raise
        expected_head = source_rev.get(up["id"])
        if expected_head and up["head"] == expected_head:
            return True
    return False


def sync(conf, db, *, dry_run: bool = False, now_dt: dt.datetime | None = None) -> dict:
    """Run mechanical lifecycle transitions (active->suspect), orphan detection, and Q1 probation check."""
    try:
        checks = db.q(kind="check")
    except DataError as exc:
        if exc.code == "uninitialized":
            return {"checked": 0, "marked_suspect": [], "already_suspect": [],
                    "orphans": [], "probation_proposals": []}
        raise

    marked_suspect: list[dict] = []
    already_suspect: list[dict] = []
    orphans: list[dict] = []
    probation: list[dict] = []
    checked = 0

    for rec in checks:
        d = rec["data"]
        st = d.get("status", "draft")
        if st == "retired":
            continue
        checked += 1
        s_reasons, o_reasons = _upstream_suspect_reasons(db, rec)
        if o_reasons:
            orphans.append({**numbers(rec), "id": rec["id"], "alias": rec["alias"],
                            "status": st, "reasons": o_reasons})
        if s_reasons:
            if st == "active":
                if not dry_run:
                    db.update(rec["id"], {"status": "suspect", "suspect_reasons": s_reasons},
                              expect_rev=rec["rev"])
                marked_suspect.append({**numbers(rec), "id": rec["id"], "alias": rec["alias"],
                                       "title": d.get("title"), "reasons": s_reasons,
                                       "needs_person_approval": bool(d.get("needs_person_approval"))})
            elif st == "suspect":
                if not dry_run and s_reasons != d.get("suspect_reasons"):
                    db.update(rec["id"], {"suspect_reasons": s_reasons}, expect_rev=rec["rev"])
                already_suspect.append({**numbers(rec), "id": rec["id"], "alias": rec["alias"],
                                        "title": d.get("title"), "reasons": s_reasons, "cleared": False,
                                        "needs_person_approval": bool(d.get("needs_person_approval"))})
        elif st == "suspect":
            cleared = (not o_reasons) and _is_mechanical_suspect(rec) and _has_live_matching_upstream(db, rec)
            already_suspect.append({**numbers(rec), "id": rec["id"], "alias": rec["alias"],
                                    "title": d.get("title"), "reasons": d.get("suspect_reasons") or [],
                                    "cleared": cleared,
                                    "needs_person_approval": bool(d.get("needs_person_approval"))})
        if st == "active" and not s_reasons:
            prop = evaluate_probation(rec, now_dt=now_dt)
            if prop:
                probation.append(prop)

    return {
        "checked": checked,
        "dry_run": dry_run,
        "marked_suspect": marked_suspect,
        "already_suspect": already_suspect,
        "orphans": orphans,
        "probation_proposals": probation,
    }


def _validate_git_ref(ref: str, flag: str) -> str:
    if not isinstance(ref, str) or not ref.strip() or ref.strip().startswith("-"):
        raise ChecksError(f"{flag} {ref!r} is not a valid git ref", "usage")
    return ref.strip()


def _collect_paths(repo: str | None, base: str | None, root: Path | None,
                   explicit_paths: list[str] | None, *, head_ref: str | None = None) -> dict[str, list[str]]:
    by_repo: dict[str, list[str]] = {}
    if head_ref is not None:
        head_ref = _validate_git_ref(head_ref, "--head")
    if base:
        base = _validate_git_ref(base, "--diff")
        if not repo:
            raise ChecksError("--repo is required with --diff", "usage")
        if root is None:
            raise ChecksError("--root or a git checkout is required with --diff", "usage")
        if head_ref and head_ref != "HEAD":
            changed = sorted(testing.paths(testing.git(root.resolve(), "diff", "-z", "--relative", "--name-only", f"{base}...{head_ref}")))
        else:
            changed = testing.changed_files(root.resolve(), base)
        by_repo.setdefault(repo, []).extend(changed)
    for p in explicit_paths or []:
        r, sep, rel = p.partition(":")
        if not sep or not r or not rel:
            raise ChecksError(f"--path {p!r} must be <repo>:<path>", "usage")
        by_repo.setdefault(r, []).append(rel)
    return {r: list(dict.fromkeys(ps)) for r, ps in by_repo.items()}


def _item_related_tokens(db, item_ref: str) -> tuple[dict, set[str]]:
    rec = db.get(item_ref)
    tokens = {rec["id"], rec["alias"].upper()}
    for leg in rec["data"].get("legacy") or []:
        if isinstance(leg, str):
            tokens.add(leg.upper())
    if rec["kind"] == "work_item":
        for child in db.q(kind="work_item", parent=rec["id"]):
            tokens.add(child["id"])
            tokens.add(child["alias"].upper())
            for leg in child["data"].get("legacy") or []:
                if isinstance(leg, str):
                    tokens.add(leg.upper())
    return rec, tokens


def _check_matches_item(rec: dict, item_tokens: set[str]) -> list[str]:
    hits: list[str] = []
    for raw in rec["data"].get("derived_from") or []:
        rtype, base, _ = _parse_derived_ref(raw)
        if rtype == "signal_group":
            continue
        if base in item_tokens or base.upper() in item_tokens:
            hits.append(f"derived_from {raw}")
    return hits


def _bump_last_selected(db, records: list[dict]) -> None:
    ts = now()
    for rec in records:
        counts = _default_counts(rec["data"].get("counts"))
        counts["last_selected"] = ts
        try:
            db.update(rec["id"], {"counts": counts}, expect_rev=rec["rev"])
        except DataError:
            pass


def select(
    conf,
    db,
    *,
    repo: str | None = None,
    base: str | None = None,
    root: Path | None = None,
    paths: list[str] | None = None,
    item: str | None = None,
    record_use: bool = False,
    head_ref: str | None = None,
) -> dict:
    """Select active checks (and informational suspect checks / scoped decisions) for a diff or paths."""
    if not base and not paths and not item:
        raise ChecksError("pass at least one of --diff, --path, or --item", "usage")
    by_repo = _collect_paths(repo, base, root, paths, head_ref=head_ref)
    pipe = pipeline_mod.status(conf)

    try:
        all_checks = db.q(kind="check")
    except DataError as exc:
        if exc.code == "uninitialized":
            return {
                "paths": [f"{r}:{p}" for r, ps in sorted(by_repo.items()) for p in ps],
                "checks": [], "suspect": [], "decisions": [],
                "stages": {k: pipe["stages"][k]["mode"] for k in ("checks", "review_selection", "merge_check", "decisions")},
            }
        raise

    active_found: dict[str, tuple[dict, list[str]]] = {}
    suspect_found: dict[str, tuple[dict, list[str]]] = {}
    decisions_found: dict[str, tuple[dict, list[str]]] = {}

    for rec in all_checks:
        st = rec["data"].get("status")
        if st not in ("active", "suspect"):
            continue
        scopes = rec["data"].get("scopes") or []
        hits: list[str] = []
        for r, rels in sorted(by_repo.items()):
            for rel in rels:
                if testing.scope_matches(scopes, r, rel):
                    reason = f"scope matches {r}:{rel}"
                    if reason not in hits:
                        hits.append(reason)
        if hits:
            bucket = active_found if st == "active" else suspect_found
            bucket[rec["id"]] = (rec, hits)

    if pipe["stages"]["decisions"]["mode"] != "off":
        for r, rels in sorted(by_repo.items()):
            for _, (rec, hits) in testing.scope_aliases(
                db, r, rels, kinds=("decision",), closed_statuses=("proposed", "rejected")
            ).items():
                if rec["data"].get("scope") == "person":
                    continue
                entry = decisions_found.setdefault(rec["id"], (rec, []))
                for h in hits:
                    reason = f"scope matches {r}:{h}"
                    if reason not in entry[1]:
                        entry[1].append(reason)

    if item:
        _, tokens = _item_related_tokens(db, item)
        for rec in all_checks:
            st = rec["data"].get("status")
            if st not in ("active", "suspect"):
                continue
            hits = _check_matches_item(rec, tokens)
            if not hits:
                continue
            bucket = active_found if st == "active" else suspect_found
            entry = bucket.setdefault(rec["id"], (rec, []))
            for h in hits:
                if h not in entry[1]:
                    entry[1].append(h)

    selected_out = []
    recs_to_bump: list[dict] = []
    for rec, reasons in sorted(active_found.values(), key=lambda x: x[0]["alias"]):
        eff, probation, enforced = _effective_mode(pipe, rec["alias"])
        if eff != "off":
            recs_to_bump.append(rec)
        selected_out.append({
            **_short(rec),
            "reasons": reasons,
            "effective_mode": eff,
            "on_probation": probation,
            "enforced": enforced and not probation,
        })

    # PS-1: never mutate store records for checks whose effective mode is off.
    if record_use and recs_to_bump:
        _bump_last_selected(db, recs_to_bump)

    suspect_out = [
        {**_short(rec), "reasons": reasons}
        for rec, reasons in sorted(suspect_found.values(), key=lambda x: x[0]["alias"])
    ]
    decisions_out = [
        {
            **numbers(rec),
            "id": rec["id"],
            "alias": rec["alias"],
            "legacy": rec["data"].get("legacy", []),
            "title": rec["data"].get("title"),
            "status": rec["data"].get("status"),
            "decision_origin": rec["data"].get("decision_origin"),
            "origin_weight": store_model.decision_origin_weight(rec["data"].get("decision_origin")),
            "foldable": rec["data"].get("decision_origin") == "ai_recommended",
            "scopes": rec["data"].get("scopes", []),
            "created_at": _record_created_at(rec),
            "no_check_reason": rec["data"].get("no_check_reason"),
            "manual": bool(rec["data"].get("manual")),
            "manual_reason": rec["data"].get("manual_reason") or (
                rec["data"]["manual"] if isinstance(rec["data"].get("manual"), str) else None),
            "verify": rec["data"].get("verify"),
            "evidence": rec["data"].get("evidence"),
            "reasons": reasons,
        }
        for rec, reasons in sorted(
            decisions_found.values(),
            key=lambda x: (-store_model.decision_origin_weight(x[0]["data"].get("decision_origin")), x[0]["alias"]),
        )
    ]

    return {
        "paths": [f"{r}:{p}" for r, ps in sorted(by_repo.items()) for p in ps],
        "checks": selected_out,
        "suspect": suspect_out,
        "decisions": decisions_out,
        "stages": {k: pipe["stages"][k]["mode"] for k in ("checks", "review_selection", "merge_check", "decisions")},
    }


def _read_evidence_file(path: Path) -> dict:
    # Check is_symlink() before exists() so dangling symlinks are refused too.
    if path.is_symlink():
        raise ChecksError(f"{path}: refusing to read symlink", "invalid")
    if not path.exists():
        return {"evidence": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ChecksError(f"cannot read evidence {path}: {exc}", "invalid") from exc
    if not isinstance(data, dict):
        raise ChecksError(f"evidence {path} must be a JSON object", "invalid")
    return data


def _write_evidence_file(path: Path, data: dict) -> None:
    if path.is_symlink():
        raise ChecksError(f"{path}: refusing to write symlink", "invalid")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _is_valid_waiver(db, waived_by: str | None, reason: str | None) -> bool:
    if not waived_by or not isinstance(reason, str) or not reason.strip():
        return False
    try:
        rec = db.get(waived_by)
    except DataError:
        return False
    return rec["kind"] == "decision" and rec["data"].get("status") == "decided"


def record(
    conf,
    db,
    *,
    from_findings: str | None = None,
    check_ref: str | None = None,
    outcome: str | None = None,
    acted: bool = False,
    ignored: bool = False,
    testrun: str | None = None,
    commit: str | None = None,
    waived_by: str | None = None,
    reason: str | None = None,
    by: str | None = None,
    evidence_path: str | None = None,
    approval_words: str | None = None,
    proof: list[str] | None = None,
    root: Path | None = None,
) -> dict:
    """Record check results and update behavioral counts (§4.3).

    Passing checks update `last_selected` only (never `hit`); findings increment `hit`,
    plus `acted` when fixed or `ignored` when unaddressed without a recorded reason/waiver.
    """
    if bool(from_findings) == bool(check_ref):
        raise ChecksError("pass exactly one of --from <findings.jsonl> or --check <ref>", "usage")
    if acted and ignored:
        raise ChecksError("cannot combine --acted and --ignored", "usage")

    ts = now()
    updated_checks: list[dict] = []
    recorded_results: dict[str, dict] = {}
    skipped_non_checks: list[str] = []

    if from_findings:
        try:
            entries = findings_mod.read_findings(Path(from_findings).expanduser())
        except (OSError, findings_mod.FindingError) as exc:
            raise ChecksError(f"cannot read findings {from_findings}: {exc}", "invalid") from exc

        per_check: dict[str, list[dict]] = {}
        rec_cache: dict[str, dict] = {}
        for entry in entries:
            fid = entry["id"]
            try:
                rec = db.get(fid)
            except DataError as exc:
                if exc.code in ("not_found", "ambiguous"):
                    skipped_non_checks.append(fid)
                    continue
                raise
            if rec["kind"] != "check":
                skipped_non_checks.append(fid)
                continue
            rec_cache[rec["id"]] = rec
            per_check.setdefault(rec["id"], []).append(entry)

        for cid, flist in per_check.items():
            rec = rec_cache[cid]
            counts = _default_counts(rec["data"].get("counts"))
            open_must_fix = False
            for f in flist:
                counts["hit"] += 1
                counts["last_hit"] = ts
                counts["last_selected"] = ts
                if f["fixed_here"]:
                    counts["acted"] += 1
                elif f.get("waived_by") or f.get("reason"):
                    pass  # explained or waived: neither acted nor ignored (§4.3)
                else:
                    counts["ignored"] += 1
                # MC-2: open must-fix blocks unless backed by a decided waiver + reason.
                if f["level"] == "must-fix" and not f["fixed_here"]:
                    if not _is_valid_waiver(db, f.get("waived_by"), f.get("reason")):
                        open_must_fix = True
            new_rec = db.update(rec["id"], {"counts": counts}, expect_rev=rec["rev"])["record"]
            updated_checks.append({"alias": new_rec["alias"], "counts": counts, "findings": len(flist)})
            recorded_results[new_rec["alias"]] = {
                "outcome": "failed" if open_must_fix else "passed",
                "findings": flist,
                "at": ts,
                **({"commit": commit} if commit else {}),
                **({"by": by} if by else {}),
            }
    else:
        if outcome not in ("passed", "failed", "waived"):
            raise ChecksError("--outcome must be passed, failed or waived", "usage")
        if outcome == "waived" and (not waived_by or not reason):
            raise ChecksError("--outcome waived requires both --waived-by <decision> and --reason", "usage")
        rec = db.get(check_ref)
        if rec["kind"] != "check":
            raise ChecksError(f"{check_ref} is a {rec['kind']}, not a check", "usage")
        vmode = rec["data"].get("verify")
        proofs = [x.strip() for x in (proof or []) if x and x.strip()]
        if outcome == "passed" and vmode == "manual" and not (approval_words and approval_words.strip()):
            raise ChecksError(
                f"{check_ref} is a manual check: a passing verdict needs --approval-words "
                "(the person's own words)", "usage")
        if outcome == "passed" and vmode == "agent" and not proofs:
            raise ChecksError(
                f"{check_ref} is verified by an agent: a passing verdict needs at least one --proof "
                "(screenshot or log path, TR-… alias, or URL)", "usage")
        tr_rec = None
        if testrun:
            tr_rec = db.get(testrun)
            if tr_rec["kind"] != "testrun":
                raise ChecksError(f"{testrun} is a {tr_rec['kind']}, not a testrun", "usage")
        if waived_by:
            wdec = db.get(waived_by)
            if wdec["kind"] != "decision" or wdec["data"].get("status") != "decided":
                raise ChecksError(f"--waived-by {waived_by} must be a decided decision", "invalid")

        counts = _default_counts(rec["data"].get("counts"))
        counts["last_selected"] = ts
        if outcome == "failed":
            counts["hit"] += 1
            counts["last_hit"] = ts
            if acted:
                counts["acted"] += 1
            elif ignored or not (waived_by or reason):
                counts["ignored"] += 1
        elif outcome == "waived":
            counts["hit"] += 1
            counts["last_hit"] = ts
        # Passing checks are not hits (§4.3): only last_selected is updated.

        upd: dict = {"counts": counts}
        if outcome == "passed" and vmode in ("manual", "agent"):
            if not commit and root is not None:
                commit = testing.head_commit(root.resolve())[0]
            if not commit:
                raise ChecksError(
                    "a manual or agent verdict is for one commit: pass --commit <sha>, or --repo/--root to use HEAD",
                    "usage")
        if outcome == "passed" and vmode == "manual":
            # Verify reads this stored verdict, never caller-supplied results.
            upd["manual_verdict"] = {
                "outcome": "passed", "approval_words": approval_words.strip(), "at": ts, "commit": commit,
                **({"by": by} if by else {}), **({"proof": proofs} if proofs else {}),
            }
        elif outcome == "passed" and vmode == "agent":
            upd["agent_verdict"] = {"proof": proofs, "at": ts, "commit": commit}
        new_rec = db.update(rec["id"], upd, expect_rev=rec["rev"])["record"]
        if tr_rec is not None:
            db.link(tr_rec["id"], "verifies", rec["id"])
        updated_checks.append({"alias": new_rec["alias"], "outcome": outcome, "counts": counts})
        entry: dict = {"outcome": outcome, "at": ts}
        if tr_rec is not None:
            entry["testrun"] = tr_rec["alias"]
        if commit:
            entry["commit"] = commit
        if waived_by:
            entry["waived_by"] = waived_by
        if reason:
            entry["reason"] = reason
        if by:
            entry["by"] = by
        if proofs:
            entry["proof"] = proofs
        recorded_results[new_rec["alias"]] = entry

    if evidence_path:
        ep = Path(evidence_path).expanduser()
        ev = _read_evidence_file(ep)
        ev_section = ev.setdefault("evidence", {})
        if not isinstance(ev_section, dict):
            ev_section = {}
            ev["evidence"] = ev_section
        ck_section = ev_section.setdefault("checks", {})
        if not isinstance(ck_section, dict):
            ck_section = {}
            ev_section["checks"] = ck_section
        res_map = ck_section.setdefault("results", {})
        if not isinstance(res_map, dict):
            res_map = {}
            ck_section["results"] = res_map
        res_map.update(recorded_results)
        _write_evidence_file(ep, ev)

    return {
        "recorded": updated_checks,
        "results": recorded_results,
        "skipped": skipped_non_checks,
    }


def _first_commit_time(root: Path, base: str, head_ref: str = "HEAD") -> str | None:
    try:
        out = testing.git(root, "log", "--reverse", "--format=%cI", f"{base}..{head_ref}")
    except testing.TestsError:
        return None
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    return lines[0] if lines else None


def _matching_testruns(db, check_rec: dict) -> list[dict]:
    """Return testruns (in creation order) verifying this check or its own derived_from upstreams."""
    aliases = {check_rec["alias"].upper()}
    for raw in check_rec["data"].get("derived_from") or []:
        rtype, base, _ = _parse_derived_ref(raw)
        if rtype != "signal_group":
            aliases.add(base.upper())
    try:
        runs = db.q(kind="testrun")
    except DataError as exc:
        if exc.code == "uninitialized":
            return []
        raise
    matched = [r for r in runs if {v.upper() for v in r["data"].get("verifies", [])} & aliases]
    return sorted(matched, key=lambda r: r["id"])


def _has_passing_testrun_at_head(
    runs: list[dict],
    head_sha: str | None,
    *,
    head_dirty: bool = False,
    is_bug: bool = False,
) -> tuple[bool, str | None, str]:
    """Check Q2 requirement: passing testrun at HEAD (clean worktree), and red-then-green for bugs."""
    if head_dirty:
        return False, None, "working tree has uncommitted changes; commit and rerun tests"
    if not runs:
        return False, None, "no recorded testrun verifies this test check"
    ordered = sorted(runs, key=lambda r: r["id"])
    if is_bug:
        reds = [i for i, r in enumerate(ordered) if r["data"].get("expect") == "fail" and testing.met(r["data"])]
        if not reds:
            return False, None, "bug requires a recorded failing reproduction testrun before the fix"
        greens = [r for i, r in enumerate(ordered)
                  if i > reds[0] and r["data"].get("expect") != "fail" and testing.met(r["data"])]
    else:
        greens = [r for r in ordered if r["data"].get("expect") != "fail" and testing.met(r["data"])]
    if not greens:
        return False, None, "no passing testrun recorded"
    for r in reversed(greens):
        d = r["data"]
        if d.get("dirty"):
            continue
        if head_sha and d.get("commit") != head_sha:
            continue
        return True, r["alias"], ""
    last = greens[-1]
    if last["data"].get("dirty"):
        return False, last["alias"], f"latest testrun {last['alias']} ran on uncommitted changes"
    if head_sha:
        return False, last["alias"], (
            f"latest testrun {last['alias']} is on {(last['data'].get('commit') or 'none')[:12]}, "
            f"not HEAD {head_sha[:12]}"
        )
    return True, last["alias"], ""


def _scan_tree_tests(root: Path, ref: str, test_files: list[str]) -> dict:
    """Scan test files inside git tree `ref` for item/decision/check tokens."""
    out = {}
    for name in test_files:
        try:
            text = testing.git(root, "show", f"{ref}:{name}")
        except testing.TestsError:
            continue
        hits: dict[str, set] = {}
        for m in testing.TOKEN_RE.finditer(text):
            crit = hits.setdefault(m.group(1).upper(), set())
            if m.group(2):
                crit.add(m.group(2).upper())
        if hits:
            out[name] = {k: sorted(v) for k, v in hits.items()}
    return out


def _unmapped_paths(conf, db, repo: str | None, base: str | None, root: Path | None,
                    *, head_ref: str | None = None) -> list[str]:
    if not (repo and base and root):
        return []
    tests_cfg = conf.delivery.get("tests") or {}
    if not isinstance(tests_cfg, dict) or repo not in tests_cfg:
        return []
    resolved_root = root.resolve()
    if head_ref and head_ref != "HEAD":
        try:
            rc = testing.repo_config(conf, repo)
            all_files = sorted(testing.paths(testing.git(resolved_root, "ls-tree", "-r", "-z", "--name-only", head_ref)))
            test_files = [f for f in all_files if testing.matches(f, rc["files"])]
            test_set = set(test_files)
            changed = sorted(testing.paths(testing.git(
                resolved_root, "diff", "-z", "--relative", "--name-only", "--diff-filter=AMCR", f"{base}...{head_ref}"
            )))
            if any(testing.matches(p, rc.get("full_triggers")) for p in changed):
                return []
            ignore = rc.get("ignore") or []
            sources = [p for p in changed if p not in test_set and not testing.matches(p, ignore)]
            unmapped: list[str] = []
            for path in sources:
                mapped = False
                for rule in rc.get("map", []):
                    m = re.fullmatch(rule["from"], path)
                    if not m:
                        continue
                    try:
                        target = m.expand(rule["to"])
                    except (re.error, IndexError):
                        continue
                    if target in test_set:
                        mapped = True
                        break
                if not mapped:
                    unmapped.append(path)
            if unmapped:
                scoped = testing.scope_aliases(db, repo, sources)
                dec_scoped = {
                    k: v for k, v in testing.scope_aliases(db, repo, sources, kinds=("decision",),
                                                           closed_statuses=("proposed", "rejected")).items()
                    if v[0]["data"].get("scope") != "person"
                }
                scoped.update(dec_scoped)
                scoped.update(testing.scope_aliases(db, repo, sources, kinds=("check",),
                                                    closed_statuses=("draft", "suspect", "retired")))
                if scoped:
                    covered = set()
                    for hits in _scan_tree_tests(resolved_root, head_ref, test_files).values():
                        for key in set(hits) & set(scoped):
                            covered.update(scoped[key][1])
                    unmapped = [p for p in unmapped if p not in covered]
            return unmapped
        except testing.TestsError:
            return []
    try:
        sel = testing.select(conf, db, repo, resolved_root, base=base)
        return list(sel.get("unmapped") or [])
    except testing.TestsError as exc:
        if exc.code == "empty_selection":
            return list(exc.extra.get("unmapped") or [])
        return []


def _finding_dedup_key(f: dict) -> tuple:
    return (
        f.get("id", "").upper(),
        f.get("location", ""),
        f.get("level", ""),
        bool(f.get("fixed_here")),
        bool(f.get("reusable")),
        f.get("waived_by") or "",
        f.get("reason") or "",
    )


def _agent_proof_at_head(ck_rec: dict, head_sha: str | None) -> bool:
    """The stored agent proof exists and was recorded for HEAD (same rule as manual verdicts)."""
    av = ck_rec["data"].get("agent_verdict") or {}
    return bool(av.get("proof") and av.get("commit") and head_sha and av["commit"] == head_sha)


def _res_matches_head(res: dict | None, head_sha: str | None) -> bool:
    """True when `res` has no commit or its commit matches `head_sha`."""
    if not isinstance(res, dict):
        return False
    rec_commit = res.get("commit")
    if head_sha and isinstance(rec_commit, str) and rec_commit and rec_commit != head_sha:
        return False
    return True


def verify(
    conf,
    db,
    *,
    repo: str | None = None,
    base: str | None = None,
    root: Path | None = None,
    paths: list[str] | None = None,
    item: str | None = None,
    evidence_path: str | None = None,
    findings_paths: list[str] | None = None,
    results: dict | None = None,
    head_ref: str | None = None,
) -> dict:
    """Verify selected checks before merge (MC-1..MC-6, §8)."""
    pipe = pipeline_mod.status(conf)
    mc_stage = pipe["stages"]["merge_check"]
    mc_mode = mc_stage["mode"]
    rs_stage = pipe["stages"]["review_selection"]
    ck_stage = pipe["stages"]["checks"]
    ck_mode = ck_stage["mode"]

    if mc_mode == "off":
        return {
            "mode": "off",
            "effective_mode": "off",
            "verdict": "skipped",
            "blocked": False,
            "would_block": False,
            "selected": [],
            "suspect": [],
            "probation": [],
            "unmapped": [],
            "violations": [],
        }

    by_repo = _collect_paths(repo, base, root, paths, head_ref=head_ref)
    sel = select(conf, db, repo=repo, base=base, root=root, paths=paths, item=item,
                 record_use=True, head_ref=head_ref)

    # Determine target commit, dirty state, and baseline `since` (§3.1).
    head_sha = None
    head_dirty = False
    first_commit_at = None
    if head_ref is not None:
        head_ref = _validate_git_ref(head_ref, "--head")
    if root is not None:
        if head_ref and head_ref != "HEAD":
            try:
                head_sha = testing.git(root.resolve(), "rev-parse", "--verify", f"{head_ref}^{{commit}}").strip()
            except testing.TestsError as exc:
                raise ChecksError(f"--head {head_ref!r} could not be resolved to a commit: {exc}", "usage") from exc
            head_dirty = False
        else:
            head_sha, head_dirty = testing.head_commit(root.resolve())
        if base:
            first_commit_at = _first_commit_time(root.resolve(), base, head_ref or "HEAD")

    item_rec = db.get(item) if item else None
    change_time = first_commit_at or (_record_created_at(item_rec) if item_rec else None)
    mc_since = mc_stage.get("since")
    rs_since = rs_stage.get("since")
    mc_baseline_downgraded = bool(
        mc_mode == "enforce" and mc_since and change_time and not _after_since(change_time, mc_since)
    )
    rs_baseline_downgraded = bool(
        rs_stage["mode"] == "enforce" and rs_since and change_time and not _after_since(change_time, rs_since)
    )
    baseline_downgraded = mc_baseline_downgraded or rs_baseline_downgraded
    eff_mc_mode = "suggest" if baseline_downgraded else mc_mode

    # Map every identifier (id, alias, legacy numbers) of selected checks to canonical alias.
    selected_recs = {ck["id"]: db.get(ck["id"]) for ck in sel["checks"]}
    ident_to_alias: dict[str, str] = {}
    for ck in sel["checks"]:
        for key in _check_ident_keys(selected_recs[ck["id"]]):
            ident_to_alias[key] = ck["alias"].upper()

    def canonical_key(raw_key: str) -> str:
        up = raw_key.upper()
        return ident_to_alias.get(up, up)

    # Gather check results from evidence file, explicit --results, and --findings files.
    merged_results: dict[str, dict] = {}
    ep = Path(evidence_path).expanduser() if evidence_path else None
    ev_doc = _read_evidence_file(ep) if ep is not None else None
    if isinstance(ev_doc, dict):
        prev = (ev_doc.get("evidence") or {}).get("checks") or {}
        if isinstance(prev, dict) and isinstance(prev.get("results"), dict):
            for k, v in prev["results"].items():
                if isinstance(v, dict):
                    merged_results[canonical_key(k)] = dict(v)
    if isinstance(results, dict):
        for k, v in results.items():
            if isinstance(v, dict):
                merged_results[canonical_key(k)] = dict(v)

    findings_by_check: dict[str, list[dict]] = {}
    seen_findings: dict[str, set[tuple]] = {}

    def add_finding(alias_key: str, entry: dict) -> None:
        dk = _finding_dedup_key(entry)
        bucket = seen_findings.setdefault(alias_key, set())
        if dk not in bucket:
            bucket.add(dk)
            findings_by_check.setdefault(alias_key, []).append(entry)

    for fp in findings_paths or []:
        try:
            entries = findings_mod.read_findings(Path(fp).expanduser())
        except (OSError, findings_mod.FindingError) as exc:
            raise ChecksError(f"cannot read findings {fp}: {exc}", "invalid") from exc
        for f in entries:
            add_finding(canonical_key(f["id"]), f)

    for alias_key, res in merged_results.items():
        if isinstance(res.get("findings"), list):
            for f in res["findings"]:
                if isinstance(f, dict):
                    add_finding(alias_key, f)

    violations: list[dict] = []
    check_results_out: dict[str, dict] = {}
    probation_list: list[dict] = []
    is_bug = bool(item_rec and (item_rec["data"].get("type") or item_rec["data"].get("work_type")) == "bug")

    for ck in sel["checks"]:
        alias = ck["alias"]
        if ck["effective_mode"] == "off":
            continue
        if ck["on_probation"]:
            probation_list.append({"alias": alias, "title": ck["title"], "effective_mode": ck["effective_mode"]})
            check_results_out[alias] = {"status": "probation", "blocking": False}
            continue  # MC-4: checks on probation never block.

        require_check = (ck["enforced"] if eff_mc_mode == "enforce" else True)
        require_testrun = (eff_mc_mode == "enforce" and ck["enforced"])  # Q2: testrun required under enforce only
        res = merged_results.get(alias.upper())
        res_fresh = _res_matches_head(res, head_sha)
        ck_findings = findings_by_check.get(alias.upper(), [])

        # MC-2: open must-fix findings without a decided waiver + reason.
        open_mf = []
        for f in ck_findings:
            if f.get("level") == "must-fix" and not f.get("fixed_here"):
                if not _is_valid_waiver(db, f.get("waived_by"), f.get("reason")):
                    open_mf.append(f)
        if open_mf and require_check:
            violations.append({
                "rule": "MC-2",
                "check": alias,
                "message": f"{alias} has {len(open_mf)} open must-fix finding(s) without a decided waiver",
                "findings": open_mf,
            })

        # MC-1: every required active check must have a passing result in this change.
        if not require_check:
            check_results_out[alias] = {
                "status": (res or {}).get("outcome") or ("findings" if ck_findings else "not_enforced"),
                "blocking": False,
                "effective_mode": ck["effective_mode"],
            }
            continue

        ck_rec = selected_recs[ck["id"]]
        ck_kind = ck["kind"]
        waived_ok = bool(
            res_fresh and res and res.get("outcome") == "waived"
            and _is_valid_waiver(db, res.get("waived_by"), res.get("reason"))
        )
        if ck_kind == "guard":
            ok = (bool(res_fresh and res and res.get("outcome") == "passed") or waived_ok) and not open_mf
            if not (bool(res_fresh and res and res.get("outcome") == "passed") or waived_ok):
                stale = bool(res and not res_fresh)
                violations.append({
                    "rule": "MC-1",
                    "check": alias,
                    "message": (
                        f"guard check {alias} result is for an older commit, not HEAD"
                        if stale else f"guard check {alias} has no passing result"
                    ),
                })
            check_results_out[alias] = {
                "status": "passed" if ok else ("failed" if open_mf else "missing"),
                "kind": "guard",
                "blocking": (not ok) and eff_mc_mode == "enforce",
            }
        elif ck_kind == "rubric":
            mv = ck_rec["data"].get("manual_verdict")
            if ck_rec["data"].get("verify") == "manual":
                # Manual: only the stored verdict with the person's approval words counts; caller-supplied
                # results and findings do not (a decided waiver still does).
                has_verdict = (
                    bool(isinstance(mv, dict) and mv.get("outcome") == "passed"
                         and (mv.get("approval_words") or "").strip()
                         and mv.get("commit") and head_sha and mv["commit"] == head_sha)
                    or waived_ok
                )
            else:
                needs_proof = ck_rec["data"].get("verify") == "agent"  # unset = pre-field check, exempt
                has_verdict = (
                    bool(res_fresh and res and res.get("outcome") == "passed"
                         and (not needs_proof or _agent_proof_at_head(ck_rec, head_sha)))
                    or waived_ok
                    or (bool(ck_findings) and not open_mf)
                )
            if not has_verdict:
                stale = bool(res and not res_fresh)
                violations.append({
                    "rule": "MC-1",
                    "check": alias,
                    "message": (
                        f"rubric check {alias} verdict is for an older commit, not HEAD"
                        if stale else (
                            f"manual check {alias} has no stored person verdict (record with --approval-words)"
                            if ck_rec["data"].get("verify") == "manual"
                            else f"rubric check {alias} has no independent review verdict")
                    ),
                })
            passed = has_verdict and not open_mf
            check_results_out[alias] = {
                "status": "passed" if passed else ("failed" if open_mf else "missing"),
                "kind": "rubric",
                "blocking": (not passed) and eff_mc_mode == "enforce",
            }
        elif ck_kind == "test":
            review_passed = bool(res_fresh and res and res.get("outcome") == "passed")
            runs = _matching_testruns(db, ck_rec)
            if res and res.get("testrun"):
                try:
                    tr = db.get(res["testrun"])
                    if tr["kind"] == "testrun" and all(r["id"] != tr["id"] for r in runs):
                        runs.append(tr)
                except DataError:
                    pass
            tr_ok, tr_alias, tr_msg = _has_passing_testrun_at_head(
                runs, head_sha, head_dirty=head_dirty, is_bug=is_bug,
            )
            if require_testrun:
                # Q2: under merge_check: enforce, require a passing testrun at HEAD (red-then-green for bugs).
                mc1_ok = tr_ok or waived_ok
                if not mc1_ok:
                    violations.append({
                        "rule": "MC-1",
                        "check": alias,
                        "message": f"enforced test check {alias}: {tr_msg}",
                    })
                passed = mc1_ok and not open_mf
                check_results_out[alias] = {
                    "status": "passed" if passed else "failed",
                    "kind": "test",
                    "testrun": tr_alias,
                    "blocking": not passed,
                }
            else:
                mc1_ok = review_passed or tr_ok or waived_ok
                if not mc1_ok:
                    violations.append({
                        "rule": "MC-1",
                        "check": alias,
                        "message": f"test check {alias} has no passing review verdict or testrun",
                    })
                passed = mc1_ok and not open_mf
                check_results_out[alias] = {
                    "status": "passed" if passed else ("failed" if open_mf else "missing"),
                    "kind": "test",
                    **({"testrun": tr_alias} if tr_alias else {}),
                    "blocking": False,
                }

    # MC-3: unmapped changed paths (SEL-7).
    unmapped = _unmapped_paths(conf, db, repo, base, root, head_ref=head_ref)
    if unmapped:
        violations.append({
            "rule": "MC-3",
            "message": f"unmapped changed source path(s) (SEL-7): {', '.join(unmapped)}",
            "unmapped": unmapped,
        })

    # MC-6: when checks: enforce and merge_check: enforce (reported as suggest if baseline_downgraded).
    if ck_mode == "enforce" and mc_mode == "enforce":
        ck_since = ck_stage.get("since")
        active_checks = [r for r in db.q(kind="check") if r["data"].get("status") == "active"]
        covered_refs: set[str] = set()
        for ac in active_checks:
            for raw in ac["data"].get("derived_from") or []:
                covered_refs.add(raw.upper())
        if active_checks:
            for full_ac in db.get_many([ac["id"] for ac in active_checks]):
                if "error" in full_ac:
                    continue
                for edge in (full_ac.get("links") or {}).get("out", []):
                    if edge.get("rel") == "derived_from":
                        covered_refs.add(edge["dst"].upper())

        for dec in sel["decisions"]:
            if not _after_since(dec.get("created_at"), ck_since):
                continue
            if _manual_ok(dec):
                continue
            dec_tokens = {dec["id"].upper(), dec["alias"].upper()}
            for leg in dec.get("legacy") or []:
                if isinstance(leg, str) and leg:
                    dec_tokens.add(leg.upper())
                    dec_tokens.add(leg.rsplit("/", 1)[-1].upper())
            if not (dec_tokens & covered_refs):
                violations.append({
                    "rule": "MC-6",
                    "source": dec["alias"],
                    "message": f"decision {dec['alias']} in diff scope has no active check, stated manual reason or agent evidence",
                })

        # Check acceptance criteria of explicit --item AND any open scoped items matching the diff.
        mc6_items: dict[str, dict] = {}
        if item_rec is not None:
            mc6_items[item_rec["id"]] = item_rec
        for r, rels in sorted(by_repo.items()):
            for _, (srec, _) in testing.scope_aliases(db, r, rels).items():
                mc6_items.setdefault(srec["id"], srec)
        for irec in sorted(mc6_items.values(), key=lambda x: x["alias"]):
            if not _after_since(_record_created_at(irec), ck_since):
                continue
            acceptance = irec["data"].get("acceptance") or []
            for idx, entry in enumerate(acceptance, 1):
                if isinstance(entry, dict):
                    cid = str(entry.get("id") or f"AC{idx}").upper()
                    if _manual_ok(entry):
                        continue
                elif isinstance(entry, str):
                    cid = f"AC{idx}"
                else:
                    continue
                ac_tokens = {f"{irec['alias'].upper()}.{cid}", f"{irec['id'].upper()}.{cid}"}
                for leg in irec["data"].get("legacy") or []:
                    if isinstance(leg, str):
                        ac_tokens.add(f"{leg.upper()}.{cid}")
                if not (ac_tokens & covered_refs):
                    violations.append({
                        "rule": "MC-6",
                        "source": f"{irec['alias']}.{cid}",
                        "message": f"acceptance criterion {irec['alias']}.{cid} has no active check, stated manual reason or agent evidence",
                    })

    would_block = bool(violations)
    if not would_block:
        verdict, blocked = "pass", False
    elif eff_mc_mode == "enforce":
        verdict, blocked = "fail", True
    elif eff_mc_mode == "observe":
        verdict, blocked = "would_block", False
    else:
        verdict, blocked = "suggest", False

    out = {
        "mode": mc_mode,
        "effective_mode": eff_mc_mode,
        "baseline_downgraded": baseline_downgraded,
        "verdict": verdict,
        "blocked": blocked,
        "would_block": would_block,
        "commit": head_sha,
        "selected": [c["alias"] for c in sel["checks"]],
        "results": check_results_out,
        "suspect": sel["suspect"],
        "probation": probation_list,
        "unmapped": unmapped,
        "violations": violations,
        "at": now(),
    }

    # MC-5: write verdict, selected checks and results into gate evidence (`checks` key).
    if ep is not None:
        ev = _read_evidence_file(ep)
        ev_section = ev.setdefault("evidence", {})
        if not isinstance(ev_section, dict):
            ev_section = {}
            ev["evidence"] = ev_section
        preserved: dict[str, dict] = {}
        for k, v in merged_results.items():
            preserved[k] = dict(v)
        for alias, entry in check_results_out.items():
            key = alias.upper()
            base_entry = preserved.pop(key, {})
            preserved[alias] = {**base_entry, **entry}
        ev_section["checks"] = {
            "status": "passed" if not blocked else "failed",
            "verdict": verdict,
            "mode": mc_mode,
            "effective_mode": eff_mc_mode,
            "would_block": would_block,
            "commit": head_sha,
            "selected": out["selected"],
            "results": preserved,
            "suspect": [s["alias"] for s in sel["suspect"]],
            "probation": [p["alias"] for p in probation_list],
            "unmapped": unmapped,
            "violations": violations,
            "at": out["at"],
        }
        _write_evidence_file(ep, ev)
        out["evidence"] = str(ep)

    return out
