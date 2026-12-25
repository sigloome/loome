"""Deterministic half of feedback reconciliation (docs/design/automatic-feedback-chain.md §6).

Collects signals from enabled sources, prunes >90d events (PV-4), rebuilds fingerprint groups,
creates/reopens telemetry work items past threshold (with regression detection), runs mechanical
check transitions (`checks.sync`), flags stalled chains, records `<state-root>/feedback/last-reconcile.json`,
and returns `next_actions` filtered strictly by enabled stages (PS-1..PS-5).

Python standard library only; names no host tool.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
if str(LOOME_ROOT) not in sys.path:
    sys.path.insert(0, str(LOOME_ROOT))

from data import DataError, numbers
from core.handoff import drafts as handoff_drafts
from core.store import model as store_model
import checks as checks_mod
import decision_check
import digest_router as digest_router_mod
import findings as findings_mod
import work_items as work_items_mod
import pipeline as pipeline_mod
import signals as signals_mod

LAST_RECONCILE_NAME = "last-reconcile.json"
REPORTS_INDEX_NAME = "reports.json"
DRAFTS_DIR_NAME = "drafts"
DEFAULT_DIGEST_BATCH_SIZE = 10
HIGH_CONFIDENCE_HARNESS_COUNT = 5
HIGH_CONFIDENCE_HARNESS_SESSIONS = 3
DIGEST_REF_PREFIX = "digest:"
_URL_RE = re.compile(r"https?://[^\s<>)\"']+")
_FIELD_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,47}$")
_SAFE_FP_RE = re.compile(r"^[A-Za-z0-9_.-]{4,64}$")
HARNESS_DETAIL_TOKENS = (
    "loome", "delivery.py", "loome.py", "loome_data.py",
    "commit_gate", "rm_guard", "signal_hook", "session_rules",
    ".loome/", "core/hooks/", "core/skills/",
)


class FeedbackError(ValueError):
    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


def last_reconcile_path(state_root: Path) -> Path:
    return signals_mod.feedback_dir(state_root) / LAST_RECONCILE_NAME


def _mtime_iso(path: Path) -> str:
    try:
        ts = path.stat().st_mtime
    except OSError:
        return signals_mod.iso_now()
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _project_key(conf) -> str:
    root = getattr(conf, "root", None)
    project = getattr(conf, "project", None)
    if root is not None:
        canon = signals_mod.resolve_canonical_repo_root(Path(root))
        if signals_mod.is_autopilot_worktree_path(canon) and isinstance(project, str) and project.strip():
            return f"project:{project.strip()}"
        return str(canon)
    if isinstance(project, str) and project.strip():
        return f"project:{project.strip()}"
    return "default"


_NON_ERROR_EXIT1_PROBES = frozenset({"grep", "rg", "egrep", "fgrep", "diff", "cmp", "test", "[", "[["})


def _is_noisy_bash_exit1(group: dict) -> bool:
    """True only for Bash exit_1 tool_error groups on known non-error probe commands."""
    if group.get("kind") != "tool_error":
        return False
    tool = str(group.get("tool") or "").strip().lower()
    err_cls = str(group.get("error_class") or "").strip().lower()
    if tool != "bash" or err_cls != "exit_1":
        return False
    head = str(group.get("command_head") or "").strip()
    if not head:
        return False
    first_tok = head.split()[0]
    cmd_base = first_tok.rsplit("/", 1)[-1].lower()
    return cmd_base in _NON_ERROR_EXIT1_PROBES


BACKLOG_ACTIONS = frozenset({"derive_checks_for_decisions"})


def _collect_testrun_events(db) -> list[dict]:
    """Emit `test_failure` and `flake` events from `testrun` records."""
    try:
        runs = db.q(kind="testrun")
    except DataError as exc:
        if exc.code == "uninitialized":
            return []
        raise
    events: list[dict] = []
    # Flake grouping ignores dirty runs and keys by (repo, commit, mode, files, command_key)
    # so normal fail->edit->pass cycles before commit or different commands never collide.
    by_commit_target: dict[tuple, list[dict]] = {}
    for rec in runs:
        d = rec.get("data") or {}
        if d.get("expect") == "fail":
            continue
        repo = str(d.get("repo") or "")
        mode = str(d.get("mode") or "")
        files = tuple(sorted(str(f) for f in (d.get("files") or []) if isinstance(f, str))[:5])
        cmd_key = "" if files else str(d.get("command") or "")[:64]
        code_key = ",".join(files) if files else cmd_key
        commit = str(d.get("commit") or "")
        outcome = str(d.get("outcome") or "")
        at = d.get("at") or rec.get("updated_at") or signals_mod.iso_now()
        session = str(d.get("transcript") or rec["alias"])
        if commit and not d.get("dirty"):
            by_commit_target.setdefault((repo, commit, mode, files, cmd_key), []).append(rec)
        if outcome in ("failed", "error"):
            features = {"tool": f"{repo}:{mode}", "error_class": outcome, "code": code_key or "unknown"}
            detail = f"testrun {rec['alias']} ({repo}/{mode}) {outcome}: {', '.join(files) or d.get('command', '')}"
            events.append({
                "at": at,
                "host": "testrun",
                "session": session,
                "repo": repo,
                "kind": "test_failure",
                "features": features,
                "subject_version": commit,
                "detail": detail,
            })

    # Flake: clean runs on the same (repo, commit, mode, files, command) had both pass and fail/error.
    for (repo, commit, mode, files, cmd_key), group in sorted(by_commit_target.items()):
        outcomes = {r["data"].get("outcome") for r in group}
        if "passed" in outcomes and outcomes & {"failed", "error"}:
            failed_runs = [r for r in group if r["data"].get("outcome") in ("failed", "error")]
            latest = max(failed_runs, key=lambda r: r["id"])
            at = latest["data"].get("at") or latest.get("updated_at") or signals_mod.iso_now()
            code_key = ",".join(files) if files else cmd_key
            features = {"tool": f"{repo}:{mode}", "error_class": "flake", "code": code_key or "unknown"}
            detail = f"flaky test on {repo}@{commit[:12]}: {', '.join(files) or cmd_key or latest['alias']}"
            events.append({
                "at": at,
                "host": "testrun",
                "session": str(latest["data"].get("transcript") or latest["alias"]),
                "repo": repo,
                "kind": "flake",
                "features": features,
                "subject_version": commit,
                "detail": detail,
            })
    return events


def _collect_review_finding_events(roots: list[Path]) -> tuple[list[dict], list[dict], list[str]]:
    """Collect `review_finding` events and `reusable` candidate findings, deduplicating files across roots."""
    events: list[dict] = []
    reusable: list[dict] = []
    errors: list[str] = []
    seen_files: set[Path] = set()
    for root in roots:
        if not root or root.is_symlink() or not root.is_dir():
            continue
        root_res = root.resolve()
        for fpath in findings_mod.iter_finding_files(root):
            real = fpath.resolve()
            if real in seen_files:
                continue
            seen_files.add(real)
            try:
                entries = findings_mod.read_findings(fpath)
            except (OSError, findings_mod.FindingError) as exc:
                errors.append(str(exc))
                continue
            try:
                rel_path = real.relative_to(root_res).as_posix()
            except ValueError:
                rel_path = f"{fpath.parent.name}/{fpath.name}"
            session_id = rel_path.removesuffix(".findings.jsonl").removesuffix(".jsonl")
            at_default = _mtime_iso(fpath)
            for entry in entries:
                at = entry.get("at") or at_default
                repo = entry.get("repo") or ""
                fid = entry["id"]
                level = entry["level"]
                loc = entry["location"]
                features = {"rule_id": fid, "code": f"{repo}:{level}"}
                detail = f"{fid} ({level}) at {loc}: {entry.get('summary') or ''}".strip(": ")
                ev_fp = signals_mod.fingerprint("review_finding", features)
                events.append({
                    "at": at,
                    "host": "review",
                    "session": session_id,
                    "repo": repo,
                    "kind": "review_finding",
                    "features": features,
                    "fingerprint": ev_fp,
                    "detail": detail,
                })
                if entry.get("reusable"):
                    reusable.append({
                        "id": fid,
                        "fingerprint": ev_fp,
                        "location": loc,
                        "level": level,
                        "repo": repo,
                        "summary": signals_mod.redact(entry.get("summary") or "", signals_mod.MAX_DETAIL),
                        "file": rel_path,
                    })
    return events, reusable, errors


def _collect_decision_conflict_events(db) -> list[dict]:
    """Scan open work items with decision_check and emit `decision_conflict` events."""
    try:
        items = db.q(kind="work_item")
    except DataError as exc:
        if exc.code == "uninitialized":
            return []
        raise
    events: list[dict] = []
    for it in items:
        if it["data"].get("status") in ("done", "cancelled", "released", "declined", "duplicate", "archived"):
            continue
        try:
            res = decision_check.check(db, it["id"])
        except (DataError, decision_check.DecisionCheckError):
            continue
        at = it.get("updated_at") or signals_mod.iso_now()
        for conflict in res.get("conflicts") or []:
            decs = sorted(conflict.get("decisions") or [])
            ckind = str(conflict.get("kind") or "conflict")
            features = {"error_class": ckind, "code": ",".join(decs) or it["alias"]}
            events.append({
                "at": at,
                "host": "decisions",
                "session": it["alias"],
                "repo": "",
                "kind": "decision_conflict",
                "features": features,
                "detail": f"decision conflict ({ckind}): {', '.join(decs)}",
            })
        for finding in res.get("findings") or []:
            if finding.get("kind") == "superseded":
                dec_name = str(finding.get("decision") or "")
                features = {"error_class": "superseded", "rule_id": dec_name or it["alias"]}
                events.append({
                    "at": at,
                    "host": "decisions",
                    "session": it["alias"],
                    "repo": "",
                    "kind": "decision_conflict",
                    "features": features,
                    "detail": f"work item {it['alias']} linked to superseded decision {dec_name}",
                })
    return events


def _collect_bot_feedback_events(state_root: Path) -> list[dict]:
    """Read optional `<state-root>/bot/feedback.jsonl` entries (thumbs down / run failures)."""
    bot_dir = Path(state_root) / "bot"
    fb_file = bot_dir / "feedback.jsonl"
    if bot_dir.is_symlink() or fb_file.is_symlink() or not fb_file.is_file():
        return []
    events: list[dict] = []
    try:
        with fb_file.open("r", encoding="utf-8", errors="replace") as fh:
            for lineno, raw in enumerate(fh, 1):
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                thumb = obj.get("thumb")
                rating = obj.get("rating")
                is_failure = (
                    obj.get("kind") == "bot_failure"
                    or obj.get("ok") is False
                    or thumb in ("down", "-1", -1, "negative")
                    or rating in ("down", "bad", "negative", -1)
                )
                if not is_failure:
                    continue
                at = obj.get("at") or obj.get("ts") or _mtime_iso(fb_file)
                session = str(obj.get("run_id") or obj.get("session") or f"bot-{lineno}")
                repo = str(obj.get("repo") or obj.get("project") or "")
                err_cls = str(obj.get("error_class") or obj.get("reason") or thumb or "failure")
                detail = str(obj.get("detail") or obj.get("error") or err_cls)
                events.append({
                    "at": at,
                    "host": "bot",
                    "session": session,
                    "repo": repo,
                    "kind": "bot_failure",
                    "features": {"tool": "bot", "error_class": err_cls, "code": repo or "default"},
                    "subject_version": str(obj.get("subject_version") or ""),
                    "detail": detail,
                })
    except OSError:
        return []
    return events


def _group_sample_detail(group: dict) -> str:
    samples = group.get("sample_details")
    if isinstance(samples, list) and samples:
        first = samples[0]
        if isinstance(first, str):
            return first
    single = group.get("sample_detail")
    return single if isinstance(single, str) else ""


def _group_session_count(group: dict) -> int:
    ws = group.get("window_sessions")
    if isinstance(ws, list):
        return len(ws)
    if isinstance(ws, int):
        return ws
    return 0


def _group_latest_version(group: dict) -> str | None:
    lv = group.get("latest_version")
    if isinstance(lv, str) and lv.strip():
        return lv.strip()
    vers = group.get("versions")
    if isinstance(vers, list) and vers:
        last = vers[-1]
        if isinstance(last, str) and last.strip():
            return last.strip()
    return None


# Signal kinds that mark a rule which should have held but did not (a prompt or a "continue" nudge).
RULE_VIOLATION_KINDS = ("permission", "nudge")


def is_harness_group(group: dict) -> bool:
    """True when a signal group points at the harness (loome) rather than business code (§7)."""
    if group.get("kind") in RULE_VIOLATION_KINDS:
        return True
    if "loome" in (group.get("repos") or []):
        return True
    samples = group.get("sample_details") or []
    if isinstance(samples, str):
        samples = [samples]
    for sample in samples:
        low = str(sample).lower()
        if any(tok in low for tok in HARNESS_DETAIL_TOKENS):
            return True
    return False


def _add_intake_args(source: str, ref: str, title: str, summary: str, *,
                     repos: list[str] | None = None, received_at: str | None = None,
                     subject_version: str | None = None, by: str = "reconcile"):
    is_tel = source == "telemetry"
    return SimpleNamespace(
        source=source,
        ref=ref,
        title=title,
        summary=summary,
        requester="reconcile",
        assignee=None,
        type="bug" if is_tel else None,
        bucket="telemetry" if is_tel else "work",
        visibility="private",
        status="intake",
        repo=repos or [],
        priority=None,
        link=[],
        received_at=received_at,
        due=None,
        trigger=None,
        derived_from=[],
        depends_on=[],
        subject_version=subject_version,
        by=by,
    )


def _is_telemetry_item(item: dict) -> bool:
    return item.get("bucket") == "telemetry" or item.get("source") == "telemetry"


def _should_touch_existing_intake(prev: dict, group: dict, *, reg_on: bool) -> bool:
    """True only when a new signal or a qualifying regression/reopen requires updating `prev`."""
    latest_ver = _group_latest_version(group)
    last_seen = group.get("last_seen")
    if prev.get("status") not in work_items_mod.OPEN_STATES:
        if prev.get("status") == "archived" and _is_telemetry_item(prev) and not prev.get("fixed_in"):
            if prev.get("reason_code") in work_items_mod.NON_REOPENING_ARCHIVE_REASON_CODES:
                return False
            return bool(last_seen and not work_items_mod.WorkItems._is_older_time(last_seen, prev.get("archived_at")))
        if not reg_on:
            return False
        fixed_in = prev.get("fixed_in")
        if not (isinstance(fixed_in, str) and fixed_in.strip() and latest_ver):
            return False
        prior_versions = set(prev.get("seen_versions") or [])
        if prev.get("subject_version"):
            prior_versions.add(prev["subject_version"])
        if not work_items_mod.WorkItems._is_newer_version(latest_ver, fixed_in, prior_versions):
            return False
        if work_items_mod.WorkItems._is_older_time(last_seen, prev.get("fixed_in_at")):
            return False
        return True
    # Open intake item: only append to `seen` when the group has newer events than already recorded.
    if not last_seen:
        return False
    prev_times = [prev.get("received_at"), prev.get("updated_at")]
    for entry in prev.get("seen") or []:
        if isinstance(entry, dict) and entry.get("at"):
            prev_times.append(entry["at"])
    known = [t for t in (checks_mod._parse_iso(x) for x in prev_times) if t is not None]
    last_dt = checks_mod._parse_iso(last_seen)
    if last_dt is None or not known:
        return False
    return last_dt > max(known)


def _safe_get(db, ref: str) -> dict | None:
    try:
        return db.get(ref)
    except DataError:
        return None


def _stalled_chains(conf, db, pipe: dict, *, intake_items: list[dict]) -> dict:
    """Detect stalled chains (§6, §8.3) for enabled stages only."""
    stages = pipe["stages"]
    stalled: dict[str, list[dict]] = {
        "decisions_without_checks": [],
        "merged_without_fixed_in": [],
        "merged_without_merge_check": [],
    }
    try:
        all_checks = db.q(kind="check")
    except DataError as exc:
        if exc.code == "uninitialized":
            return stalled
        raise

    # 1. Decisions in force with no active/draft check while `checks` (non-external) and `decisions` are enabled.
    if (stages["checks"]["mode"] != "off"
            and stages["checks"]["provider"] != "external"
            and stages["decisions"]["mode"] != "off"):
        ck_since = stages["checks"].get("since")
        live_checks = [r for r in all_checks if r["data"].get("status") != "retired"]
        covered: set[str] = set()
        for ck in live_checks:
            for raw in ck["data"].get("derived_from") or []:
                covered.add(raw.upper())
        if live_checks:
            for full in db.get_many([c["id"] for c in live_checks]):
                if "error" in full:
                    continue
                for edge in (full.get("links") or {}).get("out", []):
                    if edge.get("rel") == "derived_from":
                        covered.add(edge["dst"].upper())
        for dec in db.q(kind="decision"):
            d = dec["data"]
            if d.get("status") != "decided" or d.get("scope") == "person":
                continue
            if checks_mod._manual_ok(d):
                continue
            if ck_since and not checks_mod._after_since(checks_mod._record_created_at(dec), ck_since):
                continue
            tokens = checks_mod._check_ident_keys(dec)
            if not (tokens & covered):
                origin = d.get("decision_origin")
                stalled["decisions_without_checks"].append({
                    **numbers(dec), "id": dec["id"], "alias": dec["alias"],
                    "title": d.get("title"), "scopes": d.get("scopes", []),
                    "decision_origin": origin,
                    "origin_weight": store_model.decision_origin_weight(origin),
                    "foldable": origin == "ai_recommended",
                })
        stalled["decisions_without_checks"].sort(
            key=lambda row: (-row["origin_weight"], row["alias"])
        )

    # 2. Telemetry work items whose work is merged/done but `fixed_in` was never recorded.
    if stages["regression"]["mode"] != "off" and stages["regression"]["provider"] != "external":
        for item in intake_items:
            if not _is_telemetry_item(item) or item.get("fixed_in"):
                continue
            st = item.get("status")
            done_linked = False
            if st in ("done", "released") or item.get("phase") in ("merged", "released", "completed"):
                done_linked = True
            elif st == "in_progress" and item.get("work_items"):
                done_linked = all(
                    (rec := _safe_get(db, wi)) is not None and (
                        rec["data"].get("status") in ("done", "released")
                        or rec["data"].get("phase") in ("merged", "released", "completed")
                    )
                    for wi in item["work_items"]
                )
            elif st == "in_progress":
                try:
                    children = db.q(kind="work_item", parent=item["_id"])
                except DataError:
                    children = []
                if children:
                    done_linked = all(
                        c["data"].get("status") in ("done", "released")
                        or c["data"].get("phase") in ("merged", "released", "completed")
                        for c in children
                    )
            if done_linked:
                stalled["merged_without_fixed_in"].append({
                    **item.get("_numbers", {}), "id": item["_id"], "alias": item["_alias"],
                    "ref": item.get("ref"), "title": item.get("title"),
                })

    # 3. Backstop (§8.3): merged work item without passing `checks` verdict when merge_check == enforce.
    if stages["merge_check"]["mode"] == "enforce":
        mc_since = stages["merge_check"].get("since")
        for it in db.q(kind="work_item"):
            d = it["data"]
            if d.get("phase") not in ("merged", "released", "completed"):
                continue
            if mc_since and not checks_mod._after_since(checks_mod._record_created_at(it), mc_since):
                continue
            has_pass = False
            for entry in reversed(d.get("phase_history") or []):
                ev_rel = entry.get("evidence")
                if not isinstance(ev_rel, str) or not ev_rel:
                    continue
                ev_path = Path(ev_rel).expanduser()
                if not ev_path.is_absolute() and getattr(conf, "root", None):
                    ev_path = Path(conf.root) / ev_path
                if ev_path.is_symlink() or not ev_path.is_file():
                    continue
                try:
                    ev_data = json.loads(ev_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                ck_ev = ((ev_data.get("evidence") or {}).get("checks")
                         if isinstance(ev_data, dict) else None)
                if isinstance(ck_ev, dict) and ck_ev.get("verdict") == "pass":
                    has_pass = True
                    break
            if not has_pass:
                stalled["merged_without_merge_check"].append({
                    **numbers(it), "id": it["id"], "alias": it["alias"],
                    "title": d.get("title"), "phase": d.get("phase"),
                })

    return stalled


def reconcile(
    conf,
    db,
    state_root: Path,
    *,
    user_root: Path | None = None,
    loome_root: Path | None = None,
    env: dict | None = None,
    retention_days: int = signals_mod.RETENTION_DAYS,
    now_dt: dt.datetime | None = None,
    since_days: int | None = None,
    prune_triggers: bool = True,
    dry_run: bool = False,
) -> dict:
    """Run the deterministic half of feedback reconciliation and persist last-reconcile.json.

    When `dry_run=True`, performs no disk or store mutations (skips trigger GC, event writes/pruning,
    `groups.json`, intake writes/archiving, `checks.sync` mutations, and `last-reconcile.json`).
    """
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days <= 0:
        raise FeedbackError("retention_days must be a positive integer (PV-4)", "usage")
    if since_days is not None and (isinstance(since_days, bool) or not isinstance(since_days, int) or since_days <= 0):
        raise FeedbackError("since_days must be a positive integer (values above retention_days add nothing)", "usage")
    sr = Path(state_root)
    pipe = pipeline_mod.status(conf, user_root=user_root)
    stages = pipe["stages"]
    warnings: list[str] = list(pipe.get("warnings") or [])
    ts = (now_dt or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Signals stage (PV-1..PV-6, PS-1, PS-5).
    proj_key = _project_key(conf)
    trigger_tag = hashlib.sha256(proj_key.encode("utf-8")).hexdigest()[:16]
    trigger_pruned = (
        signals_mod.prune_trigger_files(sr, now_dt=now_dt, keep_tags={trigger_tag})
        if (prune_triggers and not dry_run) else {"removed_files": 0, "removed_tags": 0, "skipped_locked": 0}
    )
    signals_summary = {"mode": stages["signals"]["mode"], "provider": stages["signals"]["provider"],
                       "collected": 0, "appended": 0, "pruned": 0}
    reusable_findings: list[dict] = []
    pending_new_events: list[dict] = []
    if stages["signals"]["mode"] != "off":
        if stages["signals"]["provider"] != "external":
            new_events: list[dict] = []
            # Personal sessions only when PV-1 consent is effective (and not bot/cloud, PV-6).
            if pipe["sessions"]["effective"]:
                seen = len(pipe["warnings"])
                pipeline_mod.resolve_signal_hosts(pipe, user_root)
                warnings.extend(pipe["warnings"][seen:])
                new_events.extend(signals_mod.collect_transcript_events(
                    loome_root=loome_root or LOOME_ROOT,
                    env=env,
                    since_days=since_days or pipe["thresholds"]["window_days"],
                    user_root=user_root,
                    hosts=pipe["signals_hosts"]["effective"],
                    warnings=warnings,
                ))
            # Shared sources follow the project's signals mode.
            new_events.extend(_collect_testrun_events(db))
            finding_roots = [sr / "requirements"]
            if getattr(conf, "workdir", None):
                finding_roots.append(Path(conf.workdir))
            rf_events, reusable_findings, rf_errors = _collect_review_finding_events(finding_roots)
            warnings.extend(rf_errors)
            new_events.extend(rf_events)
            new_events.extend(_collect_decision_conflict_events(db))
            new_events.extend(_collect_bot_feedback_events(sr))

            signals_summary["collected"] = len(new_events)
            if dry_run:
                pending_new_events = new_events
            elif new_events:
                res = signals_mod.append_events(sr, new_events, retention_days=retention_days, now_dt=now_dt)
                signals_summary["appended"] = res["appended"]
                signals_summary["pruned"] = res["pruned"]["removed_events"]
            else:
                pruned = signals_mod.prune_events(sr, retention_days=retention_days, now_dt=now_dt)
                signals_summary["pruned"] = pruned["removed_events"]
        elif not dry_run:
            # PS-5: do not collect when external, but still enforce PV-4 90-day retention on local log.
            pruned = signals_mod.prune_events(sr, retention_days=retention_days, now_dt=now_dt)
            signals_summary["pruned"] = pruned["removed_events"]

    # 2. Grouping stage.
    grouping_summary = {"mode": stages["grouping"]["mode"], "total_groups": 0, "crossing": 0}
    groups_data: dict = {"groups": [], "crossing": []}
    if stages["grouping"]["mode"] != "off":
        evs = signals_mod.load_events(sr)
        if dry_run and pending_new_events:
            seen_keys = {signals_mod._event_dedup_key(e) for e in evs}
            ref_now = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
            cutoff = (ref_now - dt.timedelta(days=retention_days)) if retention_days > 0 else None
            for raw in pending_new_events:
                try:
                    ev = signals_mod.validate_event(raw)
                except signals_mod.SignalError:
                    continue
                if cutoff is not None and signals_mod.parse_iso(ev["at"]) < cutoff:
                    continue
                key = signals_mod._event_dedup_key(ev)
                if key not in seen_keys:
                    seen_keys.add(key)
                    evs.append(ev)
        groups_data = signals_mod.group_events(
            evs,
            thresholds=pipe["thresholds"],
            thresholds_by_kind=pipe.get("thresholds_by_kind") or None,
            state_root=None if dry_run else sr,
            now_dt=now_dt,
        )
        grouping_summary["total_groups"] = groups_data["total_groups"]
        grouping_summary["crossing"] = len(groups_data["crossing"])

    # 3. Intake & Regression stages.
    intake_needed = stages["intake"]["mode"] != "off" or stages["regression"]["mode"] != "off"
    rules = (work_items_mod.load_rules(conf.rules_path)
             if intake_needed and getattr(conf, "rules_path", None) else None)
    intake_q = (
        work_items_mod.WorkItems(db, getattr(conf, "project", None), rules, delivery_cfg=getattr(conf, "delivery", None))
        if intake_needed else None
    )
    existing_intake = intake_q.all() if intake_q is not None else []
    existing_by_fp = {
        i.get("ref"): i for i in existing_intake
        if _is_telemetry_item(i) and isinstance(i.get("ref"), str)
    }
    suppressed_fps: set[str] = {
        ref[3:]
        for ref, item in existing_by_fp.items()
        if ref.startswith("fp:")
        and item.get("status") == "archived"
        and item.get("reason_code") in work_items_mod.NON_REOPENING_ARCHIVE_REASON_CODES
    }
    dismissed_check_fps: set[str] = set()
    if stages["checks"]["mode"] != "off":
        try:
            for ck in db.q(kind="check"):
                reason = ck["data"].get("retired_reason")
                dismissed = isinstance(reason, str) and reason.strip().lower().startswith("expected:")
                if ck["data"].get("status") == "retired" and dismissed:
                    for raw_ref in ck["data"].get("derived_from") or []:
                        if isinstance(raw_ref, str) and raw_ref.startswith("fp:"):
                            dismissed_check_fps.add(raw_ref[3:])
        except DataError as exc:
            if exc.code != "uninitialized":
                raise
    blocked_fps = suppressed_fps | dismissed_check_fps

    intake_created: list[dict] = []
    intake_updated: list[dict] = []
    regressed_items: list[dict] = []
    archived_telemetry: list[dict] = []
    stale_work_candidates: list[dict] = []

    if (intake_q is not None
            and stages["intake"]["mode"] != "off"
            and stages["intake"]["provider"] != "external"):
        reg_on = stages["regression"]["mode"] != "off" and stages["regression"]["provider"] != "external"
        # Permission groups go to the audit (a next action below), not to one work item per fingerprint.
        groups_to_process: dict[str, dict] = {
            g["fingerprint"]: g
            for g in groups_data.get("crossing") or []
            if g.get("route") != "audit"
            and g["fingerprint"] not in blocked_fps
            and not (_is_noisy_bash_exit1(g) and f"fp:{g['fingerprint']}" not in existing_by_fp)
        }
        if reg_on:
            for g in groups_data.get("groups") or []:
                if g.get("route") == "audit" or g["fingerprint"] in suppressed_fps:
                    continue
                ref = f"fp:{g['fingerprint']}"
                prev = existing_by_fp.get(ref)
                if prev and prev.get("fixed_in") and prev.get("status") not in work_items_mod.OPEN_STATES:
                    groups_to_process.setdefault(g["fingerprint"], g)

        for fp, g in sorted(groups_to_process.items()):
            ref = f"fp:{fp}"
            prev = existing_by_fp.get(ref)
            if prev is not None and not _should_touch_existing_intake(prev, g, reg_on=reg_on):
                continue
            latest_ver = _group_latest_version(g)
            pass_ver = latest_ver if (reg_on or prev is None) else None
            sample = _group_sample_detail(g)
            sess_count = _group_session_count(g)
            title = f"[{g['kind']}] {sample or fp}"[:120]
            summary = (
                f"Signal group {ref}: {g['window_count']} events across {sess_count} session(s) "
                f"(hosts: {', '.join(g.get('hosts') or []) or 'unknown'}). "
                f"Detail: {sample}"
            ).strip()
            try:
                if dry_run:
                    continue
                out = intake_q.add(_add_intake_args(
                    "telemetry", ref, title, summary,
                    repos=g.get("repos") or [],
                    received_at=g.get("last_seen"),
                    subject_version=pass_ver,
                ))
            except (DataError, work_items_mod.WorkItemError) as exc:
                # One group the store rejects must not abort the whole run; report it and go on.
                # Storage or setup failures still abort.
                if exc.code != "invalid":
                    raise
                warnings.append(f"skipped signal group {ref}: {exc}")
                continue
            if out.get("regressed") or out.get("reopened"):
                regressed_items.append(out)
            elif out.get("duplicate_ref"):
                intake_updated.append(out)
            else:
                intake_created.append(out)

        # Hygiene pass: auto-archive idle telemetry `intake` items; surface stale `work` items without mutating them.
        hygiene_cfg = pipe.get("hygiene") or pipeline_mod.DEFAULT_HYGIENE
        if not dry_run:
            stale_res = intake_q.archive_stale(
                bucket="telemetry",
                days=int(hygiene_cfg.get("stale_telemetry_days", 30)),
                by="reconcile",
                now_dt=now_dt,
            )
            archived_telemetry = stale_res.get("archived") or []

        existing_intake = intake_q.all()
        existing_by_fp = {
            i.get("ref"): i for i in existing_intake
            if _is_telemetry_item(i) and isinstance(i.get("ref"), str)
        }

        cur_utc = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
        work_cutoff = cur_utc - dt.timedelta(days=int(hygiene_cfg.get("stale_work_days", 60)))
        grace_cutoff = cur_utc - dt.timedelta(days=int(hygiene_cfg.get("needs_info_grace_days", 14)))
        for item in existing_intake:
            if item.get("bucket") != "work":
                continue
            st = item.get("status")
            if st == "intake":
                last_dt = work_items_mod._last_activity_dt(item)
                if last_dt is not None and last_dt <= work_cutoff:
                    stale_work_candidates.append({
                        **item.get("_numbers", {}), "id": item["_id"], "alias": item["_alias"],
                        "status": st, "title": item.get("title"), "reason": "idle_intake",
                        "updated_at": item.get("updated_at"),
                    })
            elif st == "needs_info" and item.get("revisit_at"):
                rev_dt = work_items_mod._parse_iso_dt(item.get("revisit_at"))
                if rev_dt is not None and rev_dt <= grace_cutoff:
                    stale_work_candidates.append({
                        **item.get("_numbers", {}), "id": item["_id"], "alias": item["_alias"],
                        "status": st, "title": item.get("title"), "reason": "overdue_needs_info",
                        "revisit_at": item.get("revisit_at"),
                    })

    # 4. Decisions stage: in `suggest` mode, list in-force decisions lacking `scopes` (§2).
    decisions_without_scopes: list[dict] = []
    if stages["decisions"]["mode"] == "suggest":
        try:
            for dec in db.q(kind="decision"):
                d = dec["data"]
                if d.get("status") == "decided" and d.get("scope") != "person" and not d.get("scopes"):
                    origin = d.get("decision_origin")
                    decisions_without_scopes.append({
                        **numbers(dec), "id": dec["id"], "alias": dec["alias"], "title": d.get("title"),
                        "decision_origin": origin,
                        "origin_weight": store_model.decision_origin_weight(origin),
                        "foldable": origin == "ai_recommended",
                    })
            decisions_without_scopes.sort(
                key=lambda row: (-row["origin_weight"], row["alias"])
            )
        except DataError as exc:
            if exc.code != "uninitialized":
                raise

    # 5. Checks stage: mechanical transitions, orphans, Q1 probation, draft checks.
    checks_sync_res = {"checked": 0, "marked_suspect": [], "already_suspect": [],
                       "orphans": [], "probation_proposals": []}
    draft_checks: list[dict] = []
    derived_fps: set[str] = set()
    if stages["checks"]["mode"] != "off":
        checks_sync_res = checks_mod.sync(conf, db, dry_run=dry_run, now_dt=now_dt)
        try:
            for ck in db.q(kind="check"):
                # A retired check derived from fp:<fp> whose `retired_reason` starts with "expected:"
                # dismisses the signal (the behaviour is intended, so no check can hold it).
                reason = ck["data"].get("retired_reason")
                dismissed = isinstance(reason, str) and reason.strip().lower().startswith("expected:")
                if ck["data"].get("status") != "retired" or dismissed:
                    for raw_ref in ck["data"].get("derived_from") or []:
                        if isinstance(raw_ref, str) and raw_ref.startswith("fp:"):
                            derived_fps.add(raw_ref[3:])
                if ck["data"].get("status") == "draft":
                    draft_checks.append({
                        **numbers(ck), "id": ck["id"], "alias": ck["alias"],
                        "kind": ck["data"].get("kind"), "title": ck["data"].get("title"),
                        "needs_person_approval": bool(ck["data"].get("needs_person_approval")),
                        "has_oracle_evidence": bool(ck["data"].get("oracle_evidence")),
                    })
        except DataError as exc:
            if exc.code != "uninitialized":
                raise

    # Filter out reusable findings that already have a non-retired check derived from their fingerprint.
    pending_reusable_findings = [f for f in reusable_findings if f.get("fingerprint") not in derived_fps]

    pending_rule_signals = [
        {"fingerprint": g["fingerprint"], "kind": g["kind"], "title": _group_sample_detail(g) or g["fingerprint"],
         "count": g["count"], "window_count": g["window_count"], "sessions": _group_session_count(g),
         "hosts": g.get("hosts") or []}
        for g in groups_data.get("crossing") or []
        if g["kind"] in RULE_VIOLATION_KINDS and g["fingerprint"] not in (derived_fps | suppressed_fps)
    ]

    # 6. Stalled chains (§6, §8.3).
    stalled = _stalled_chains(conf, db, pipe, intake_items=existing_intake)
    # Backstop (§8.3): merged work item without merge_check -> open telemetry work item once.
    if (not dry_run
            and stalled["merged_without_merge_check"]
            and intake_q is not None
            and stages["intake"]["mode"] != "off"
            and stages["intake"]["provider"] != "external"):
        added_stalled = False
        for item in stalled["merged_without_merge_check"]:
            ref = f"fp:stalled-merge-{item['alias'].lower()}"
            if ref in existing_by_fp:
                continue
            out = intake_q.add(_add_intake_args(
                "telemetry", ref,
                f"Merged without passing merge check: {item['alias']}",
                f"Work item {item['alias']} ({item.get('title')}) reached {item.get('phase')} without a passing checks verdict.",
            ))
            if not out.get("duplicate_ref"):
                intake_created.append(out)
                added_stalled = True
        if added_stalled:
            existing_intake = intake_q.all()

    # 7. Report stage candidates (harness groups past threshold without recorded issue_url,
    #    or with new occurrences since the last reported count/last_seen -> comment draft).
    #    Skip entirely when report.destination == "local" (§7: keep everything in intake).
    report_candidates: list[dict] = []
    if stages["report"]["mode"] != "off" and stages["report"].get("destination") != "local":
        reports_idx = _load_reports_index(sr)
        for g in groups_data.get("crossing") or []:
            if not is_harness_group(g):
                continue
            fp = g["fingerprint"]
            if fp in blocked_fps or (_is_noisy_bash_exit1(g) and f"fp:{fp}" not in existing_by_fp):
                continue
            rec_rep = reports_idx.get(fp) or {}
            issue_url = rec_rep.get("issue_url") or g.get("issue_url")
            last_sent_count = int(rec_rep.get("last_sent_count") or 0)
            last_sent_seen = rec_rep.get("last_sent_last_seen")
            cur_seen = g.get("last_seen")
            newer_seen = bool(
                cur_seen and last_sent_seen
                and (checks_mod._parse_iso(cur_seen) or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
                > (checks_mod._parse_iso(last_sent_seen) or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
            )
            if not issue_url:
                report_candidates.append({
                    "fingerprint": fp,
                    "action": "new_issue",
                    "kind": g["kind"],
                    "window_count": g["window_count"],
                    "window_sessions": _group_session_count(g),
                    "sample_detail": _group_sample_detail(g),
                })
            elif int(g.get("count") or 0) > last_sent_count or newer_seen:
                report_candidates.append({
                    "fingerprint": fp,
                    "action": "comment",
                    "issue_url": issue_url,
                    "kind": g["kind"],
                    "window_count": g["window_count"],
                    "window_sessions": _group_session_count(g),
                    "sample_detail": _group_sample_detail(g),
                })

    # 8. Build `next_actions` strictly for enabled suggest/enforce stages (PS-1, PS-2, PS-3, PS-5, RC-1).
    next_actions: list[dict] = []
    checks_external = stages["checks"]["provider"] == "external"
    if stages["checks"]["mode"] in ("suggest", "enforce"):
        if draft_checks:
            next_actions.append({"action": "review_draft_checks", "stage": "checks",
                                 "count": len(draft_checks), "items": draft_checks})
        suspect_all = checks_sync_res["marked_suspect"] + checks_sync_res["already_suspect"]
        if suspect_all:
            next_actions.append({"action": "resolve_suspect_checks", "stage": "checks",
                                 "count": len(suspect_all), "items": suspect_all})
        if checks_sync_res["probation_proposals"]:
            next_actions.append({"action": "review_probation_proposals", "stage": "checks",
                                 "count": len(checks_sync_res["probation_proposals"]),
                                 "items": checks_sync_res["probation_proposals"]})
        if not checks_external and stalled["decisions_without_checks"]:
            next_actions.append({"action": "derive_checks_for_decisions", "stage": "checks",
                                 "backlog": True,
                                 "count": len(stalled["decisions_without_checks"]),
                                 "items": stalled["decisions_without_checks"]})
        if not checks_external and pending_reusable_findings:
            next_actions.append({"action": "derive_checks_from_findings", "stage": "checks",
                                 "count": len(pending_reusable_findings), "items": pending_reusable_findings})
        if not checks_external and pending_rule_signals:
            next_actions.append({"action": "derive_checks_from_signals", "stage": "checks",
                                 "count": len(pending_rule_signals), "items": pending_rule_signals})
    if stages["intake"]["mode"] == "suggest" and stages["intake"]["provider"] != "external":
        audit_groups = [
            {"fingerprint": g["fingerprint"], "title": _group_sample_detail(g) or g["fingerprint"],
             "window_count": g["window_count"], "sessions": _group_session_count(g), "hosts": g.get("hosts") or []}
            for g in groups_data.get("crossing") or []
            if g.get("route") == "audit" and g["fingerprint"] not in (derived_fps | suppressed_fps)
        ]
        if audit_groups:
            next_actions.append({"action": "audit_permission_prompts", "stage": "intake",
                                 "skill": "auditing-permission-prompts",
                                 "count": len(audit_groups), "items": audit_groups})
        new_telemetry = [
            {**i.get("_numbers", {}), "id": i["_id"], "alias": i["_alias"], "ref": i.get("ref"), "title": i.get("title")}
            for i in existing_intake if _is_telemetry_item(i) and i.get("status") == "intake"
        ]
        if new_telemetry:
            next_actions.append({"action": "triage_telemetry_intake", "stage": "intake",
                                 "count": len(new_telemetry), "items": new_telemetry})
        if stale_work_candidates:
            next_actions.append({"action": "review_stale_intake", "stage": "intake",
                                 "count": len(stale_work_candidates), "items": stale_work_candidates})
    if stages["regression"]["mode"] == "suggest" and stages["regression"]["provider"] != "external":
        if regressed_items:
            next_actions.append({"action": "review_regressions", "stage": "regression",
                                 "count": len(regressed_items), "items": regressed_items})
        if stalled["merged_without_fixed_in"]:
            next_actions.append({"action": "record_fixed_in", "stage": "regression",
                                 "count": len(stalled["merged_without_fixed_in"]),
                                 "items": stalled["merged_without_fixed_in"]})
    if stages["decisions"]["mode"] == "suggest" and decisions_without_scopes:
        next_actions.append({"action": "add_decision_scopes", "stage": "decisions",
                             "count": len(decisions_without_scopes), "items": decisions_without_scopes})
    if stages["report"]["mode"] == "suggest" and report_candidates:
        next_actions.append({"action": "draft_harness_issues", "stage": "report",
                             "count": len(report_candidates), "items": report_candidates})
    if stages["merge_check"]["mode"] == "enforce" and stalled["merged_without_merge_check"]:
        next_actions.append({"action": "review_unverified_merges", "stage": "merge_check",
                             "count": len(stalled["merged_without_merge_check"]),
                             "items": stalled["merged_without_merge_check"]})

    backlog_counts = {a["action"]: a["count"] for a in next_actions if a["action"] in BACKLOG_ACTIONS}
    backlog_review_count = sum(backlog_counts.values())
    pending_review_count = sum(a["count"] for a in next_actions if a["action"] not in BACKLOG_ACTIONS)
    enabled_stages = {s: stages[s]["mode"] for s in pipeline_mod.STAGES if stages[s]["mode"] != "off"}
    triggers_gc_removed = signals_mod.gc_trigger_files(
        sr, now=(now_dt.timestamp() if now_dt is not None else None)
    )

    pending_drafts = [
        {
            "id": d["id"],
            "adapter": d.get("adapter"),
            "target_kind": d.get("target_kind"),
            "target": d.get("target"),
            "intake_id": d.get("intake_id"),
            "event_name": d.get("event_name"),
            "payload_sha256": d.get("payload_sha256"),
        }
        for d in handoff_drafts.list_drafts(sr, status="pending")
    ]

    # Observations digest (Track B4 winning V3 split two-pass router).
    # Only run when at least one pipeline stage is enabled (keep minimal@1 clean).
    obs_digest_summary = None
    if enabled_stages:
        observations_digest = digest_router_mod.build_digest(
            sr, db=db, write=False, now_dt=now_dt,
        )
        obs_digest_summary = {
            "router_variant": observations_digest["router_variant"],
            "total_staged": observations_digest["total_staged"],
            "digest_count": observations_digest["digest_count"],
            "dropped_or_duplicate_count": observations_digest["dropped_or_duplicate_count"],
            "by_owner": observations_digest["by_owner"],
            "by_form": observations_digest["by_form"],
            "by_action": observations_digest["by_action"],
        }

    result = {
        "at": ts,
        "preset": pipe["preset"]["id"],
        "enabled_stages": enabled_stages,
        "signals": signals_summary,
        "grouping": grouping_summary,
        "trigger_files_pruned": trigger_pruned,
        "intake": {
            "mode": stages["intake"]["mode"],
            "created": intake_created,
            "updated": len(intake_updated),
            "regressed": regressed_items,
            "archived": archived_telemetry,
            "stale_work_candidates": stale_work_candidates,
        },
        "checks": {
            "mode": stages["checks"]["mode"],
            "drafts": len(draft_checks),
            "marked_suspect": checks_sync_res["marked_suspect"],
            "already_suspect": checks_sync_res["already_suspect"],
            "orphans": checks_sync_res["orphans"],
            "probation_proposals": checks_sync_res["probation_proposals"],
        },
        **({"observations_digest": obs_digest_summary} if obs_digest_summary is not None else {}),
        "stalled": stalled,
        "report_candidates": report_candidates,
        "pending_handoffs": pending_drafts,
        "next_actions": next_actions,
        "pending_review_count": pending_review_count,
        "backlog_review_count": backlog_review_count,
        "backlog_counts": backlog_counts,
        "triggers_gc_removed": triggers_gc_removed,
        "warnings": warnings,
    }
    result["backlog_digest"] = plan_backlog_digest(result)

    if not dry_run:
        # Persist `<state-root>/feedback/last-reconcile.json` scoped per canonical project key (preserving top-level `at` for doctor).
        proj_entry = {
            "at": ts,
            "preset": pipe["preset"]["id"],
            "enabled_stages": enabled_stages,
            "pending_review_count": pending_review_count,
            "backlog_review_count": backlog_review_count,
            "backlog_counts": backlog_counts,
            "trigger_files_pruned": trigger_pruned,
            "next_actions_summary": [
                {
                    "action": a["action"],
                    "stage": a["stage"],
                    "count": a["count"],
                    **({"backlog": True} if a.get("backlog") else {}),
                }
                for a in next_actions
            ],
        }
        rec_path = last_reconcile_path(sr)
        with signals_mod._feedback_lock(sr):
            existing_doc: dict = {}
            if not rec_path.is_symlink() and rec_path.is_file():
                try:
                    loaded = json.loads(rec_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        existing_doc = loaded
                except (OSError, ValueError):
                    existing_doc = {}
            raw_projects = existing_doc.get("projects")
            projects: dict = {}
            if isinstance(raw_projects, dict):
                # Drop stale temporary autopilot worktree keys so last-reconcile.json stays bounded.
                for k, v in raw_projects.items():
                    if not signals_mod.is_autopilot_worktree_path(k):
                        projects[k] = v
            projects[proj_key] = proj_entry
            state_record = {
                **proj_entry,
                "projects": projects,
            }
            signals_mod._write_atomic(
                rec_path,
                json.dumps(state_record, indent=2, ensure_ascii=False) + "\n",
                mode=0o600,
            )

    return result


# -- Idle low-priority (P3) backlog digestion (no HITL noise) ---------------


def _digest_item_key(item: dict) -> str:
    return str(item.get("alias") or item.get("fingerprint") or item.get("id") or "")


def _batch_items(items: list[dict], batch_size: int) -> list[list[dict]]:
    ordered = sorted(items, key=_digest_item_key)
    return [ordered[i:i + batch_size] for i in range(0, len(ordered), batch_size)]


def plan_backlog_digest(reconcile_result: dict, *, batch_size: int = DEFAULT_DIGEST_BATCH_SIZE) -> dict:
    """Classify auto-convergeable feedback backlog items into P3 batches without side effects.

    Only uses structural fields (`needs_person_approval`, `has_oracle_evidence`, `cleared`, orphan
    membership, and numeric crossing counts) — never free-text keyword lists.
    """
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
        raise FeedbackError("batch_size must be a positive integer", "usage")

    actions_by_name = {
        a.get("action"): (a.get("items") or [])
        for a in (reconcile_result.get("next_actions") or [])
        if isinstance(a, dict)
    }
    orphan_ids = {
        str(o.get("id") or o.get("alias"))
        for o in ((reconcile_result.get("checks") or {}).get("orphans") or [])
        if isinstance(o, dict) and (o.get("id") or o.get("alias"))
    }
    orphan_aliases = {
        str(o.get("alias"))
        for o in ((reconcile_result.get("checks") or {}).get("orphans") or [])
        if isinstance(o, dict) and o.get("alias")
    }

    draft_auto: list[dict] = []
    draft_needs_pa: list[dict] = []
    draft_missing_oracle: list[dict] = []
    for item in actions_by_name.get("review_draft_checks") or []:
        if not isinstance(item, dict):
            continue
        if item.get("needs_person_approval"):
            draft_needs_pa.append(item)
        elif item.get("has_oracle_evidence"):
            draft_auto.append(item)
        else:
            draft_missing_oracle.append(item)

    suspect_cleared: list[dict] = []
    suspect_orphaned: list[dict] = []
    suspect_review: list[dict] = []
    for item in actions_by_name.get("resolve_suspect_checks") or []:
        if not isinstance(item, dict):
            continue
        is_orphan = (str(item.get("id") or "") in orphan_ids) or (str(item.get("alias") or "") in orphan_aliases)
        if is_orphan:
            suspect_orphaned.append(item)
        elif item.get("cleared") is True and not item.get("needs_person_approval"):
            suspect_cleared.append(item)
        else:
            suspect_review.append(item)

    harness_high: list[dict] = []
    harness_low: list[dict] = []
    for item in actions_by_name.get("draft_harness_issues") or []:
        if not isinstance(item, dict):
            continue
        if (item.get("action") == "new_issue"
                and int(item.get("window_count") or 0) >= HIGH_CONFIDENCE_HARNESS_COUNT
                and int(item.get("window_sessions") or 0) >= HIGH_CONFIDENCE_HARNESS_SESSIONS):
            harness_high.append(item)
        else:
            harness_low.append(item)

    return {
        "batch_size": batch_size,
        "draft_checks": {
            "auto_reviewable": draft_auto,
            "needs_person_approval": draft_needs_pa,
            "missing_oracle": draft_missing_oracle,
            "batches": len(_batch_items(draft_auto, batch_size)),
        },
        "suspect_checks": {
            "cleared": suspect_cleared,
            "orphaned": suspect_orphaned,
            "needs_review": suspect_review,
            "batches": len(_batch_items(suspect_orphaned + suspect_review, batch_size)),
        },
        "harness_signals": {
            "high_confidence": harness_high,
            "below_threshold": harness_low,
            "batches": len(_batch_items(harness_high, batch_size)),
        },
    }


def _digest_work_item_args(ref: str, title: str, summary: str, *, by: str = "reconcile"):
    return SimpleNamespace(
        source="other",
        ref=ref,
        title=title[:120],
        summary=summary,
        requester="reconcile",
        assignee=None,
        type="chore",
        bucket="work",
        visibility="private",
        status="ready",
        repo=[],
        priority="P3",
        link=[],
        received_at=None,
        due=None,
        trigger=None,
        derived_from=[],
        depends_on=[],
        subject_version=None,
        by=by,
    )


_OPEN_DIGEST_STATES = (*work_items_mod.OPEN_STATES, "in_progress", "verifying")


def _next_digest_wave_ref(base_ref: str, existing_refs: set[str]) -> str:
    if base_ref not in existing_refs:
        return base_ref
    wave = 2
    while f"{base_ref}:w{wave}" in existing_refs:
        wave += 1
    return f"{base_ref}:w{wave}"


def digest_backlog(
    conf,
    db,
    state_root: Path,
    *,
    batch_size: int = DEFAULT_DIGEST_BATCH_SIZE,
    max_batches: int = 1,
    apply: bool = False,
    prune_triggers: bool = True,
    now_dt: dt.datetime | None = None,
) -> dict:
    """Run reconcile, plan P3 backlog batches, and (when `apply=True`) close cleared suspects and enqueue work.

    Never opens HITL notices; enqueued work items use `bucket="work"`, `priority="P3"`, `source="other"`,
    and deterministic `ref="digest:<track>:<hash>"` so reruns never flood the queue.
    """
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
        raise FeedbackError("batch_size must be a positive integer", "usage")
    if isinstance(max_batches, bool) or not isinstance(max_batches, int) or max_batches <= 0:
        raise FeedbackError("max_batches must be a positive integer", "usage")

    sr = Path(state_root)
    rec = reconcile(conf, db, sr, now_dt=now_dt, prune_triggers=(prune_triggers and apply), dry_run=not apply)
    plan = plan_backlog_digest(rec, batch_size=batch_size)
    out: dict = {
        "at": rec["at"],
        "apply": bool(apply),
        "trigger_files_pruned": rec["trigger_files_pruned"],
        "plan_summary": {
            "draft_auto_reviewable": len(plan["draft_checks"]["auto_reviewable"]),
            "draft_needs_person_approval": len(plan["draft_checks"]["needs_person_approval"]),
            "draft_missing_oracle": len(plan["draft_checks"]["missing_oracle"]),
            "suspect_cleared": len(plan["suspect_checks"]["cleared"]),
            "suspect_orphaned": len(plan["suspect_checks"]["orphaned"]),
            "suspect_needs_review": len(plan["suspect_checks"]["needs_review"]),
            "harness_high_confidence": len(plan["harness_signals"]["high_confidence"]),
            "harness_below_threshold": len(plan["harness_signals"]["below_threshold"]),
        },
        "auto_reconfirmed": [],
        "enqueued": [],
        "skipped_existing_open": [],
        "errors": [],
        "warnings": list(rec.get("warnings") or []),
    }
    if not apply:
        return out

    # 1. Deterministically re-confirm suspect checks whose upstream reasons have already cleared.
    for item in plan["suspect_checks"]["cleared"]:
        ref = item.get("id") or item.get("alias")
        if not ref:
            continue
        try:
            ck_rec = db.get(ref)
        except DataError as exc:
            out["errors"].append({"item": ref, "error": str(exc)})
            continue
        if ck_rec["data"].get("needs_person_approval"):
            continue
        try:
            checks_mod.transition(conf, db, ck_rec["id"], "active", approved_by="reconcile:auto-cleared")
            out["auto_reconfirmed"].append(item.get("alias") or ck_rec["alias"])
        except checks_mod.ChecksError as exc:
            out["errors"].append({"item": item.get("alias") or ref, "error": str(exc)})

    # 2. Enqueue at most `max_batches` open P3 work items per track (idempotent by open digest ref).
    rules = work_items_mod.load_rules(conf.rules_path) if getattr(conf, "rules_path", None) else None
    wi_q = work_items_mod.WorkItems(db, getattr(conf, "project", None), rules,
                                    delivery_cfg=getattr(conf, "delivery", None))
    existing = wi_q.all()
    open_tracks: set[str] = set()
    existing_refs: set[str] = set()
    for it in existing:
        iref = it.get("ref")
        if not isinstance(iref, str) or not iref.startswith(DIGEST_REF_PREFIX):
            continue
        existing_refs.add(iref)
        if it.get("status") in _OPEN_DIGEST_STATES:
            parts = iref.split(":", 2)
            if len(parts) >= 2:
                open_tracks.add(parts[1])

    tracks = (
        ("draft_checks", "Review auto-eligible draft checks (P3 batch)",
         plan["draft_checks"]["auto_reviewable"]),
        ("suspect_checks", "Resolve orphaned/changed suspect checks (P3 batch)",
         plan["suspect_checks"]["orphaned"] + plan["suspect_checks"]["needs_review"]),
        ("harness_signals", "Prepare local drafts for high-confidence harness signals (P3 batch)",
         plan["harness_signals"]["high_confidence"]),
    )
    for track, heading, candidates in tracks:
        if not candidates:
            continue
        if track in open_tracks:
            if track not in out["skipped_existing_open"]:
                out["skipped_existing_open"].append(track)
            continue
        batches = _batch_items(candidates, batch_size)[:max_batches]
        for batch in batches:
            keys = [_digest_item_key(c) for c in batch]
            digest_hash = hashlib.sha256("|".join(keys).encode("utf-8")).hexdigest()[:12]
            base_ref = f"{DIGEST_REF_PREFIX}{track}:{digest_hash}"
            ref = _next_digest_wave_ref(base_ref, existing_refs)
            bullet_lines = []
            for c in batch:
                ident = _digest_item_key(c)
                label = str(c.get("title") or c.get("sample_detail") or ident)
                bullet_lines.append(f"- {ident}: {signals_mod.redact(label, 80)}")
            summary = (
                f"{heading} ({len(batch)} item(s)).\n"
                "Process with `reconciling-feedback` during idle capacity; do not send externally "
                "or open HITL notices unless human approval is strictly required.\n\n"
                + "\n".join(bullet_lines)
            )
            title = f"[feedback-digest] {track} ({len(batch)})"
            created = wi_q.add(_digest_work_item_args(ref, title, summary))
            if not created.get("duplicate_ref"):
                out["enqueued"].append({
                    "track": track,
                    "ref": ref,
                    "alias": created.get("alias"),
                    "count": len(batch),
                    "items": keys,
                })
                existing_refs.add(ref)
    return out


# -- Notify: which actionable items the owner has not been told about yet -------


LAST_NOTIFIED_NAME = "last-notified.json"
NOTICE_TITLE_ITEMS = 5


def last_notified_path(state_root: Path) -> Path:
    return signals_mod.feedback_dir(state_root) / LAST_NOTIFIED_NAME


def _item_identity(item: dict) -> str | None:
    """The identity feedback.py already gives an item: record id, group/finding fingerprint, intake ref, alias."""
    # A fingerprint is unique per finding or group; a finding's `id` is its rule ID and repeats (HA-1).
    for key in ("fingerprint", "id", "ref", "alias"):
        val = item.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def actionable_keys(next_actions: list[dict]) -> dict[str, dict]:
    """`<action>:<identity>` -> {action, title} for every item of `next_actions` (already stage-filtered, PS-1)."""
    out: dict[str, dict] = {}
    for act in next_actions:
        for item in act.get("items") or []:
            ident = _item_identity(item) if isinstance(item, dict) else None
            if ident is None:
                continue
            title = item.get("title") or item.get("sample_detail") or item.get("summary") or ident
            out[f"{act['action']}:{ident}"] = {"action": act["action"], "title": str(title)}
    return out


def _read_notified(state_root: Path) -> dict:
    path = last_notified_path(state_root)
    if signals_mod.feedback_dir(state_root).is_symlink() or path.is_symlink() or not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    projects = doc.get("projects") if isinstance(doc, dict) else None
    return projects if isinstance(projects, dict) else {}


def notify_delta(conf, state_root: Path, next_actions: list[dict]) -> dict:
    """Items of `next_actions` not in this project's last-notified set (`new`) and per-action counts of them."""
    current = actionable_keys(next_actions)
    seen = set((_read_notified(state_root).get(_project_key(conf)) or {}).get("keys") or [])
    new = [{"key": k, **v} for k, v in current.items() if k not in seen]
    counts: dict[str, int] = {}
    for n in new:
        counts[n["action"]] = counts.get(n["action"], 0) + 1
    return {"new": new, "counts": counts, "current": sorted(current), "stale": bool(seen - set(current))}


@contextlib.contextmanager
def notify_lock(state_root: Path):
    """Exclusive lock over read-compute-send-save of one notification, across cron and hook runs.

    Separate from the feedback lock so a slow outlet never blocks the signal hook's appends.
    """
    fdir, _ = signals_mod._check_feedback_dirs(state_root, create=True)
    lock_file = fdir / ".notify.lock"
    signals_mod._reject_symlink(lock_file)
    fd = os.open(str(lock_file), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def commit_notified(conf, state_root: Path, keys: list[str], *, shrink: bool = True,
                    now_dt: dt.datetime | None = None) -> None:
    """Persist the notified set for this project (0600, atomic); call under `notify_lock`.

    `shrink=False` (the run had collector warnings, so `keys` may be incomplete) only adds to the saved set.
    Writes nothing when it would stay empty.
    """
    pk = _project_key(conf)
    with signals_mod._feedback_lock(state_root):
        projects = _read_notified(state_root)
        keys = set(keys)
        if not shrink:
            keys |= set((projects.get(pk) or {}).get("keys") or [])
        if not keys and pk not in projects:
            return
        projects[pk] = {"at": (now_dt or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "keys": sorted(keys)}
        signals_mod._write_atomic(last_notified_path(state_root),
                                  json.dumps({"projects": projects}, indent=2, ensure_ascii=False) + "\n", mode=0o600)


def notice_title(conf, count: int) -> str:
    return f"反馈待处理（{getattr(conf, 'project', None) or 'project'}）：新增 {count} 条"


# The notice is read by the owner in Chinese (IN-cc00a1a1); an action not listed shows its own name.
ACTION_LABEL = {
    "add_decision_scopes": "补充决定的适用范围", "audit_permission_prompts": "审计权限弹窗",
    "derive_checks_for_decisions": "为决定补检查",
    "derive_checks_from_findings": "从审查发现补检查", "derive_checks_from_signals": "从反馈信号补检查",
    "draft_harness_issues": "起草 harness 问题", "record_fixed_in": "记录修复版本",
    "resolve_suspect_checks": "处理可疑检查", "review_draft_checks": "评审草稿检查",
    "review_probation_proposals": "评审试用期提案", "review_regressions": "评审回归",
    "review_stale_intake": "清理过期 intake", "review_unverified_merges": "核对未验证的合并",
    "triage_telemetry_intake": "分诊遥测 intake",
}


def notice_body(delta: dict) -> str:
    """Counts per action, the newest few titles (as written), and how to act. Structural fields only."""
    lines = [f"{ACTION_LABEL.get(act, act)}：{n} 条" for act, n in sorted(delta["counts"].items())]
    shown = delta["new"][-NOTICE_TITLE_ITEMS:]
    lines.append("")
    lines.append("最新几条（原文）：")
    lines.extend(f"- {n['title']}" for n in reversed(shown))
    lines.append("")
    lines.append("在项目里运行 skill `reconciling-feedback` 处理；否则每日定时运行会继续汇总。")
    return "\n".join(lines)


# -- Step 8: harness feedback report (draft & confirmed send, §7) ------------


def reports_index_path(state_root: Path) -> Path:
    return signals_mod.feedback_dir(state_root) / REPORTS_INDEX_NAME


def drafts_dir(state_root: Path) -> Path:
    return signals_mod.feedback_dir(state_root) / DRAFTS_DIR_NAME


def _load_reports_index(state_root: Path) -> dict:
    p = reports_index_path(state_root)
    if p.is_symlink() or not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_reports_index_locked(state_root: Path, data: dict) -> None:
    signals_mod._write_atomic(
        reports_index_path(state_root),
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        mode=0o600,
    )


def _clean_fp(raw_fp: str) -> str:
    fp = raw_fp.strip()
    if fp.startswith("fp:"):
        fp = fp[3:]
    if not _SAFE_FP_RE.match(fp) or "/" in fp or "\\" in fp or ".." in fp:
        raise FeedbackError(f"invalid fingerprint {raw_fp!r}", "usage")
    return fp


_SAFE_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_.-]+)+$")
_PLACEHOLDER_TOKEN = "<fill before sending>"


def _strip_url_creds(raw: str) -> str:
    """Strip any embedded user[:pass]@ from an HTTP(S)/SSH URL."""
    return re.sub(r"^([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@", r"\1", raw)


def _clean_repo_slug(path: str) -> str:
    slug = re.split(r"[?#]", path, maxsplit=1)[0].strip("/")
    for suffix in ("/-/issues", "/issues", ".git"):
        if slug.endswith(suffix):
            slug = slug[:-len(suffix)].rstrip("/")
    return slug


def parse_tracker_url(url: str) -> dict:
    """Parse a git remote / tracker URL or `github:org/repo` / `gitlab:group/repo` into tracker info."""
    raw = url.strip()
    if raw.startswith("github:"):
        slug = _clean_repo_slug(raw[len("github:"):])
        if not _SAFE_REPO_RE.match(slug):
            raise FeedbackError(f"invalid github tracker repo slug {raw!r}", "invalid")
        return {"provider": "github", "host": "github.com", "repo": slug, "url": f"https://github.com/{slug}"}
    if raw.startswith("gitlab:"):
        slug = _clean_repo_slug(raw[len("gitlab:"):])
        if not _SAFE_REPO_RE.match(slug):
            raise FeedbackError(f"invalid gitlab tracker repo slug {raw!r}", "invalid")
        return {"provider": "gitlab", "host": "gitlab.com", "repo": slug, "url": f"https://gitlab.com/{slug}"}

    host, path = "", ""
    web = {}
    m_http = re.match(r"^https?://([^/\s]+)/(.+)$", raw)
    m_ssh_scheme = re.match(r"^ssh://(?:[^/@\s]+@)?([^/:\s]+)(?::\d+)?/(.+)$", raw)
    m_scp = re.match(r"^(?:[^/@\s]+@)?([^/:\s]+):([^/\s].*)$", raw)
    if m_http:
        host, path = m_http.group(1).lower(), m_http.group(2)
        netloc = host.rsplit("@", 1)[-1]
        web = {"scheme": raw.split("://", 1)[0].lower(), "netloc": netloc}
    elif m_ssh_scheme:
        host, path = m_ssh_scheme.group(1).lower(), m_ssh_scheme.group(2)
    elif m_scp and "://" not in raw:
        host, path = m_scp.group(1).lower(), m_scp.group(2)
    else:
        sanitized = _strip_url_creds(raw)
        return {"provider": "unknown", "host": "", "repo": "", "url": sanitized}

    # Strip any embedded credentials and port from host (user:pass@host:port -> host).
    if "@" in host:
        host = host.rsplit("@", 1)[1]
    if ":" in host:
        host = host.split(":", 1)[0]
    slug = _clean_repo_slug(path)
    if not host or not _SAFE_REPO_RE.match(slug):
        sanitized = _strip_url_creds(raw)
        return {"provider": "unknown", "host": host, "repo": "", "url": sanitized}
    https_url = f"https://{host}/{slug}"
    if "github" in host:
        provider = "github"
        repo_arg = slug if host == "github.com" else f"{host}/{slug}"
    elif "gitlab" in host:
        provider = "gitlab"
        repo_arg = slug if host == "gitlab.com" else f"{host}/{slug}"
    else:
        provider = "unknown"
        repo_arg = f"{host}/{slug}"
    if web.get("scheme") == "http":
        https_url = f"http://{web['netloc']}/{slug}"
    return {"provider": provider, "host": host, "repo": repo_arg, "url": https_url, **web}


def _git_remote_urls(repo_dir: Path) -> list[str]:
    urls: list[str] = []
    for args in (("remote", "get-url", "origin"), ("remote", "get-url", "--push", "--all", "origin")):
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_dir), *args],
                capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0:
            for ln in proc.stdout.splitlines():
                u = ln.strip()
                if u and u not in urls:
                    urls.append(u)
    return urls


def _has_symlink_component(path: Path, stop_at: Path | None = None) -> bool:
    cur = path
    stop_res = stop_at.resolve() if stop_at is not None else None
    while True:
        if cur.is_symlink():
            return True
        if stop_res is not None:
            try:
                if cur.resolve() == stop_res:
                    return False
            except OSError:
                return True
        if cur.parent == cur:
            return False
        cur = cur.parent


def _validate_checkout_path(raw: str, *, cand_root: Path) -> Path | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    sp = Path(raw.strip()).expanduser()
    if not sp.is_absolute() or sp.is_symlink() or not sp.is_dir():
        return None
    # Refuse a repo-level install pointing back into its own project repo.
    try:
        sp_res = sp.resolve()
        if cand_root.name == ".loome" and cand_root.parent != Path.home():
            repo_parent = cand_root.parent.resolve()
            if sp_res == repo_parent or sp_res.is_relative_to(repo_parent):
                return None
    except OSError:
        return None
    return sp


def _loome_source_checkout(loome_root: Path = LOOME_ROOT, user_root: Path | None = None) -> Path | None:
    """Locate the loome source git checkout from `<root>/local/install-source.json` or LOOME_ROOT."""
    uroot = user_root if user_root is not None else (Path.home() / ".loome")
    for cand_root in dict.fromkeys((uroot, loome_root)):
        if cand_root.is_symlink():
            continue
        # Real loome installs record the checkout path in `<install-root>/local/install-source.json`.
        local_dir = cand_root / "local"
        src_file = local_dir / "install-source.json"
        if not local_dir.is_symlink() and not src_file.is_symlink() and src_file.is_file():
            try:
                doc = json.loads(src_file.read_text(encoding="utf-8"))
                if isinstance(doc, dict):
                    sp = _validate_checkout_path(doc.get("path"), cand_root=cand_root)
                    if sp is not None:
                        return sp
            except (OSError, ValueError):
                pass
        # Fallback if a string source path was recorded directly in install-ledger.json.
        led = cand_root / "install-ledger.json"
        if not led.is_symlink() and led.is_file():
            try:
                doc = json.loads(led.read_text(encoding="utf-8"))
                if isinstance(doc, dict) and isinstance(doc.get("source"), str):
                    sp = _validate_checkout_path(doc.get("source"), cand_root=cand_root)
                    if sp is not None:
                        return sp
            except (OSError, ValueError):
                pass
    if not loome_root.is_symlink() and (loome_root / ".git").exists():
        return loome_root
    return None


def _extension_source_url(extension: str, user_root: Path | None = None) -> str | None:
    """Look up an installed user extension's git source URL in `<user-root>/user/extensions.json`."""
    uroot = user_root if user_root is not None else (Path.home() / ".loome")
    if uroot.is_symlink():
        return None
    for sub in ("user", "config"):
        parent = uroot / sub
        cand = parent / "extensions.json"
        if parent.is_symlink() or cand.is_symlink() or not cand.is_file():
            continue
        try:
            doc = json.loads(cand.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        exts = doc.get("extensions") if isinstance(doc.get("extensions"), dict) else doc
        entry = exts.get(extension)
        if not isinstance(entry, dict):
            continue
        src = entry.get("source")
        if isinstance(src, str) and src.strip():
            return src.strip()
        if isinstance(src, dict):
            for k in ("git", "url", "repo"):
                v = src.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
    return None


def resolve_destination(
    conf,
    *,
    extension: str | None = None,
    user_root: Path | None = None,
    loome_root: Path = LOOME_ROOT,
) -> dict:
    """Resolve where a harness or extension feedback report goes (§7)."""
    pipe = pipeline_mod.status(conf, user_root=user_root)
    dest = pipe["stages"]["report"].get("destination", pipeline_mod.DEFAULT_DESTINATION)
    if dest == "local":
        return {"mode": "local", "provider": "local", "url": None, "repo": None, "alternatives": [],
                "reason": "report.destination is 'local'; keep in project intake"}

    if extension:
        ext_url = _extension_source_url(extension, user_root=user_root)
        if not ext_url:
            raise FeedbackError(f"extension {extension!r} has no git source recorded in extensions.json", "invalid")
        parsed = parse_tracker_url(ext_url)
        return {"mode": "extension", "extension": extension, "alternatives": [], **parsed}

    if dest == "origin":
        src_checkout = _loome_source_checkout(loome_root=loome_root, user_root=user_root)
        urls = _git_remote_urls(src_checkout) if src_checkout is not None else []
        if not urls:
            raise FeedbackError(
                "cannot resolve 'origin' destination: no git remote found on loome source checkout",
                "invalid",
            )
        primary = parse_tracker_url(urls[0])
        alts = [parse_tracker_url(u)["url"] for u in urls[1:]]
        return {"mode": "origin", "alternatives": alts, **primary}

    parsed = parse_tracker_url(dest)
    return {"mode": "custom", "alternatives": [], **parsed}


def _parse_skill_feedback_fields(md_path: Path) -> list[dict]:
    """Extract declared feedback fields from a SKILL.md (`## Feedback fields` section or `feedback-fields:`)."""
    if md_path.is_symlink() or not md_path.is_file():
        return []
    try:
        text = md_path.read_text(encoding="utf-8")
    except OSError:
        return []
    skill_name = md_path.parent.name
    fields: list[dict] = []
    seen: set[str] = set()

    # 1. Optional frontmatter `feedback-fields:` list (`  - field_name`).
    fm_match = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    if fm_match:
        in_ff = False
        for line in fm_match.group(1).splitlines():
            if re.match(r"^feedback[-_]fields\s*:\s*$", line):
                in_ff = True
                continue
            if in_ff:
                m_item = re.match(r"^\s+-\s+([A-Za-z][A-Za-z0-9_.-]{0,47})\s*$", line)
                if m_item:
                    name = m_item.group(1)
                    if name not in seen:
                        seen.add(name)
                        fields.append({"name": name, "skill": skill_name, "description": ""})
                elif line.strip() and not line.startswith(" "):
                    in_ff = False

    # 2. Markdown section `## Feedback fields` (bullet list or table).
    sec_match = re.search(r"(?m)^##\s+Feedback\s+fields\s*$", text, re.I)
    if sec_match:
        body = text[sec_match.end():]
        nxt = re.search(r"(?m)^##\s+", body)
        if nxt:
            body = body[:nxt.start()]
        for raw in body.splitlines():
            line = raw.strip()
            if not line:
                continue
            # Table row: | `field` | description |
            if line.startswith("|"):
                cols = [c.strip().strip("`") for c in line.strip("|").split("|")]
                if cols and cols[0].lower() not in ("field", "name", "---", "") and not set(cols[0]) <= set("-:"):
                    name = cols[0]
                    if _FIELD_NAME_RE.match(name) and name not in seen:
                        seen.add(name)
                        desc = cols[1] if len(cols) > 1 else ""
                        fields.append({"name": name, "skill": skill_name, "description": desc})
                continue
            # Bullet row: - `field`: description
            m_bul = re.match(r"^[-*]\s+`?([A-Za-z][A-Za-z0-9_.-]{0,47})`?(?:\s*[:—-]\s*(.*))?$", line)
            if m_bul:
                name = m_bul.group(1)
                if name not in seen:
                    seen.add(name)
                    fields.append({"name": name, "skill": skill_name, "description": (m_bul.group(2) or "").strip()})
    return fields


def conf_config_dir(conf) -> Path | None:
    """The directory the project's config was read from (central, moved or legacy), when it has one."""
    path = getattr(conf, "path", None)
    return Path(path).parent if path else None


def collect_skill_fields(
    *,
    loome_root: Path = LOOME_ROOT,
    user_root: Path | None = None,
    project_root: Path | None = None,
    config_dir: Path | None = None,
) -> list[dict]:
    """Discover feedback fields declared across installed loome, user, external, and project skills."""
    uroot = user_root if user_root is not None else (Path.home() / ".loome")
    search_dirs: list[tuple[Path, Path]] = [
        (loome_root / "core" / "skills", loome_root),
        (uroot / "user" / "skills", uroot),
        (uroot / "local" / "external", uroot),
    ]
    if project_root is not None:
        proot = Path(project_root)
        if config_dir is not None:  # where the resolver found the project config
            under = config_dir.is_relative_to(proot)
            search_dirs.append((config_dir / "skills", proot if under else config_dir.parent))
        else:
            search_dirs.append((proot / ".loome" / "config" / "skills", proot))
        search_dirs.append((proot / ".agents" / "skills", proot))
    found: list[dict] = []
    seen_names: set[str] = set()
    for base, anchor in search_dirs:
        if _has_symlink_component(base, stop_at=anchor) or not base.is_dir():
            continue
        try:
            base_res = base.resolve()
        except OSError:
            continue
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            dp = Path(dirpath)
            dirnames[:] = sorted(d for d in dirnames if not (dp / d).is_symlink())
            if "SKILL.md" not in filenames:
                continue
            md = dp / "SKILL.md"
            if md.is_symlink():
                continue
            try:
                if not md.resolve().is_relative_to(base_res):
                    continue
            except OSError:
                continue
            for item in _parse_skill_feedback_fields(md):
                if item["name"] not in seen_names:
                    seen_names.add(item["name"])
                    found.append(item)
    return found


def _loome_version_info(loome_root: Path = LOOME_ROOT, user_root: Path | None = None) -> str:
    src = _loome_source_checkout(loome_root=loome_root, user_root=user_root)
    if src is not None:
        try:
            proc = subprocess.run(
                ["git", "-C", str(src), "rev-parse", "--short", "HEAD"],
                capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=5,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    uroot = user_root if user_root is not None else (Path.home() / ".loome")
    for cand_root in dict.fromkeys((uroot, loome_root)):
        led = cand_root / "install-ledger.json"
        if not cand_root.is_symlink() and not led.is_symlink() and led.is_file():
            try:
                doc = json.loads(led.read_text(encoding="utf-8"))
                src_info = doc.get("source") if isinstance(doc, dict) else None
                if isinstance(src_info, dict):
                    commit = src_info.get("commit")
                    if isinstance(commit, str) and commit.strip():
                        return commit.strip()[:12]
            except (OSError, ValueError):
                pass
    return "unknown"


def _load_group(state_root: Path, fp: str, thresholds: dict) -> dict:
    gp = signals_mod.groups_path(state_root)
    groups: list[dict] = []
    if not gp.is_symlink() and gp.is_file():
        try:
            doc = json.loads(gp.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and isinstance(doc.get("groups"), list):
                groups = doc["groups"]
        except (OSError, ValueError):
            groups = []
    if not groups:
        evs = signals_mod.load_events(state_root)
        if evs:
            groups = signals_mod.group_events(evs, thresholds=thresholds)["groups"]
    for g in groups:
        if isinstance(g, dict) and g.get("fingerprint") == fp:
            return g
    raise FeedbackError(f"signal group {fp!r} not found in feedback state", "not_found")


def draft_issue(
    conf,
    state_root: Path,
    raw_fp: str,
    *,
    title: str | None = None,
    extension: str | None = None,
    extra_fields: dict[str, str] | None = None,
    user_root: Path | None = None,
    loome_root: Path = LOOME_ROOT,
) -> dict:
    """Create a redacted Markdown issue/comment draft in `<state-root>/feedback/drafts/` (§7)."""
    sr = Path(state_root)
    fp = _clean_fp(raw_fp)
    pipe = pipeline_mod.status(conf, user_root=user_root)
    if pipe["stages"]["report"]["mode"] == "off":
        raise FeedbackError("report stage is off in pipeline configuration (PS-1)", "state")

    group = _load_group(sr, fp, pipe["thresholds"])
    if not extension and not is_harness_group(group):
        raise FeedbackError(
            f"signal group {fp} points at business code, not the harness; keep it in project intake (§7)",
            "invalid",
        )

    provided: dict[str, str] = {}
    for k, v in (extra_fields or {}).items():
        if not isinstance(k, str) or not _FIELD_NAME_RE.match(k.strip()):
            raise FeedbackError(f"invalid --field key {k!r}", "usage")
        provided[k.strip()] = signals_mod.redact(str(v), signals_mod.MAX_DETAIL)

    dest = resolve_destination(conf, extension=extension, user_root=user_root, loome_root=loome_root)
    reports_idx = _load_reports_index(sr)
    prev_rep = reports_idx.get(fp) or {}
    existing_issue_url = prev_rep.get("issue_url") or group.get("issue_url")
    draft_kind = "comment" if existing_issue_url else "issue"

    sample = _group_sample_detail(group)
    raw_title = (title.strip() if isinstance(title, str) and title.strip()
                 else f"[{group['kind']}] {sample or fp}")
    clean_title = signals_mod.redact(raw_title, 120)

    loome_ver = _loome_version_info(loome_root=loome_root, user_root=user_root)
    versions = group.get("versions") or []
    version_range = (f"{versions[0]}..{versions[-1]}" if len(versions) > 1
                     else (versions[0] if versions else loome_ver))

    declared = collect_skill_fields(
        loome_root=loome_root, user_root=user_root,
        project_root=getattr(conf, "root", None),
        config_dir=conf_config_dir(conf),
    )
    auto_defaults = {
        "project": str(getattr(conf, "project", None) or ""),
        "preset": pipe["preset"]["id"],
        "env": str(pipe.get("env") or "local"),
        "loome_fingerprint": loome_ver,
        "hosts": ", ".join(group.get("hosts") or []),
        "repos": ", ".join(group.get("repos") or []),
    }
    filled_fields: dict[str, str] = {}
    for item in declared:
        fname = item["name"]
        if fname in provided:
            filled_fields[fname] = provided[fname]
        elif auto_defaults.get(fname):
            filled_fields[fname] = signals_mod.redact(auto_defaults[fname], signals_mod.MAX_DETAIL)
        else:
            filled_fields[fname] = _PLACEHOLDER_TOKEN
    for k, v in sorted(provided.items()):
        filled_fields.setdefault(k, v)

    samples = [signals_mod.redact(str(s), signals_mod.MAX_DETAIL)
               for s in (group.get("sample_details") or ([sample] if sample else [])) if s]

    lines = [
        f"# {clean_title}",
        "",
        f"- **Draft kind:** {draft_kind}" + (f" on {existing_issue_url}" if existing_issue_url else ""),
        f"- **Destination:** {dest.get('url') or dest.get('mode')}",
        f"- **Kind:** `{group['kind']}`",
        f"- **Fingerprint:** `{fp}`",
        f"- **Counts:** {group.get('count', 0)} total ({group.get('window_count', 0)} in window across {_group_session_count(group)} session(s))",
        f"- **Hosts:** {', '.join(group.get('hosts') or []) or 'unknown'}",
        f"- **Loome version:** `{loome_ver}` (observed range: `{version_range}`)",
        f"- **First / last seen:** {group.get('first_seen', '')} / {group.get('last_seen', '')}",
        "",
        "## Redacted details",
        "",
    ]
    if samples:
        for s in samples:
            lines.append(f"- {s}")
    else:
        lines.append("- (no redacted detail captured)")

    if filled_fields:
        lines += ["", "## Skill-declared context", ""]
        for k, v in filled_fields.items():
            lines.append(f"- **{k}:** {v}")

    lines += ["", "---", "_Generated by loome feedback draft (no raw transcript text; confirm before sending)._", ""]
    markdown = "\n".join(lines)
    draft_sha = hashlib.sha256(markdown.encode("utf-8")).hexdigest()

    ddir = drafts_dir(sr)
    if draft_kind == "comment":
        n = len(prev_rep.get("comments") or []) + 1
        dpath = ddir / f"{fp}-comment-{n}.md"
    else:
        dpath = ddir / f"{fp}.md"

    with signals_mod._feedback_lock(sr):
        signals_mod._ensure_private_dir(ddir)
        signals_mod._write_atomic(dpath, markdown, mode=0o600)
        idx = _load_reports_index(sr)
        entry = dict(idx.get(fp) or {})
        entry.update({
            "fingerprint": fp,
            "draft_kind": draft_kind,
            "draft_path": str(dpath),
            "draft_sha256": draft_sha,
            "title": clean_title,
            "destination": dest,
            "extension": extension,
            "group_count_at_draft": int(group.get("count") or 0),
            "group_last_seen_at_draft": str(group.get("last_seen") or ""),
            "updated_at": signals_mod.iso_now(),
        })
        if existing_issue_url:
            entry["issue_url"] = existing_issue_url
        idx[fp] = entry
        _save_reports_index_locked(sr, idx)

    return {
        "fingerprint": fp,
        "draft_kind": draft_kind,
        "issue_url": existing_issue_url,
        "title": clean_title,
        "destination": dest,
        "draft_path": str(dpath),
        "draft_sha256": draft_sha,
        "skill_fields": filled_fields,
        "markdown": markdown,
        "confirmation_required": True,
    }


def _extract_gitlab_issue_iid(issue_url: str) -> str:
    m = re.search(r"/issues/(\d+)(?:[/?#]|$)", issue_url)
    if m:
        return m.group(1)
    raise FeedbackError(f"cannot extract numeric GitLab issue IID from {issue_url!r}", "invalid")


def _extract_tracker_url(stdout: str, stderr: str, *, host: str = "") -> str:
    """Prefer an issue URL on `stdout` (matching destination host / `/issues/`), falling back to `stderr`."""
    def _pick(text: str) -> str:
        urls = _URL_RE.findall(text or "")
        if not urls:
            return ""
        if host:
            host_issue = [u for u in urls if host in u.lower() and "/issues/" in u]
            if host_issue:
                return host_issue[-1]
            host_any = [u for u in urls if host in u.lower()]
            if host_any:
                return host_any[-1]
        issue_urls = [u for u in urls if "/issues/" in u]
        return issue_urls[-1] if issue_urls else urls[-1]

    return _pick(stdout) or _pick(stderr)


def _resolve_draft_path(state_root: Path, draft_path: str | None, entry: dict) -> Path:
    """Resolve and validate that the draft file lives inside `<state-root>/feedback/drafts/` without symlinks."""
    fdir = signals_mod.feedback_dir(state_root)
    ddir = drafts_dir(state_root)
    if fdir.is_symlink() or ddir.is_symlink():
        raise FeedbackError(f"{ddir}: refusing to traverse symlink", "invalid")
    if not ddir.is_dir():
        raise FeedbackError(f"draft directory {ddir} not found; run `feedback draft` first", "not_found")
    raw_target = draft_path if draft_path else entry.get("draft_path")
    if not raw_target:
        raise FeedbackError("no draft recorded; run `feedback draft` first", "not_found")
    dpath = Path(raw_target).expanduser()
    if dpath.is_symlink():
        raise FeedbackError(f"{dpath}: refusing to read symlink", "invalid")
    try:
        ddir_res = ddir.resolve()
        dpath_res = dpath.resolve()
    except OSError as exc:
        raise FeedbackError(f"cannot resolve draft path {dpath}: {exc}", "invalid") from exc
    if not dpath_res.is_relative_to(ddir_res):
        raise FeedbackError(f"draft {dpath} must be inside {ddir}", "invalid")
    if _has_symlink_component(dpath, stop_at=ddir):
        raise FeedbackError(f"{dpath}: refusing to traverse symlink", "invalid")
    if not dpath.is_file():
        raise FeedbackError(f"draft not found at {dpath}; run `feedback draft` first", "not_found")
    return dpath


GUI_URL_MAX = 7000


def _auth_ok(argv: list[str]) -> bool:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _cli_unusable_reason(cli: str, host: str) -> str:
    """Return "missing_cli" or "not_authenticated" when the tracker CLI cannot file the issue, else ""."""
    if shutil.which(cli) is None:
        return "missing_cli"
    base = [cli, "auth", "status", "--hostname", host]
    # gh: only the active account matters (a stale inactive one makes the plain check fail); an older gh that
    # does not know --active fails that call, so the plain check is the fallback.
    if cli == "gh" and _auth_ok(base + ["--active"]):
        return ""
    return "" if _auth_ok(base) else "not_authenticated"


def _dest_slug(dest: dict) -> str:
    """Repo path on the host (the destination `repo` carries a host prefix for non-default hosts)."""
    repo = str(dest.get("repo") or "")
    host = str(dest.get("host") or "")
    return repo[len(host) + 1:] if host and repo.startswith(host + "/") else repo


def _web_base(dest: dict) -> str:
    return f"{dest.get('scheme') or 'https'}://{dest.get('netloc') or dest['host']}"


def _gui_handoff(fp: str, dest: dict, title: str, dpath: Path, body_sha: str,
                 existing_issue_url: str | None, reason: str, body: str) -> dict:
    """Describe how to file the draft in the browser; nothing is recorded as sent until `feedback record`."""
    out = {"fingerprint": fp, "action": "gui", "reason": reason, "title": title, "body_path": str(dpath),
           "draft_sha256": body_sha, "destination": dest}
    if existing_issue_url:
        out["comment_on_url"] = existing_issue_url
        return out
    base = f"{_web_base(dest)}/{_dest_slug(dest)}"
    if dest.get("provider") == "gitlab":
        base += "/-/issues/new"
        full = f"{base}?issue[title]={quote(title, safe='')}&issue[description]={quote(body, safe='')}"
        title_only = f"{base}?issue[title]={quote(title, safe='')}"
    else:
        base += "/issues/new"
        full = f"{base}?title={quote(title, safe='')}&body={quote(body, safe='')}"
        title_only = f"{base}?title={quote(title, safe='')}"
    out["body_too_long"] = len(full) > GUI_URL_MAX
    out["new_issue_url"] = title_only if out["body_too_long"] else full
    return out


def _record_sent(sr: Path, fp: str, entry: dict, issue_url: str, returned_url: str,
                 existing_issue_url: str | None, dpath: Path, body_sha: str) -> str:
    """Record a filed draft (CLI send or GUI) in reports.json and on the group; returns the sent timestamp."""
    sent_at = signals_mod.iso_now()
    with signals_mod._feedback_lock(sr):
        cur_idx = _load_reports_index(sr)
        rec = dict(cur_idx.get(fp) or entry)
        rec["fingerprint"] = fp
        for k in ("gui_pending_sha256", "gui_pending_netloc", "gui_pending_repo"):
            rec.pop(k, None)
        if issue_url:
            rec["issue_url"] = issue_url
        rec["last_sent_at"] = sent_at
        rec["last_sent_sha256"] = body_sha
        shas_list = list(rec.get("sent_shas") or [])
        if body_sha not in shas_list:
            shas_list.append(body_sha)
        rec["sent_shas"] = shas_list
        if rec.get("group_count_at_draft"):
            rec["last_sent_count"] = int(rec["group_count_at_draft"])
        if rec.get("group_last_seen_at_draft"):
            rec["last_sent_last_seen"] = str(rec["group_last_seen_at_draft"])
        if existing_issue_url:
            comments = list(rec.get("comments") or [])
            comments.append({"at": sent_at, "url": returned_url, "draft_path": str(dpath), "sha256": body_sha})
            rec["comments"] = comments
        cur_idx[fp] = rec
        _save_reports_index_locked(sr, cur_idx)

        # Also record `issue_url` directly on the group in groups.json when present.
        gp = signals_mod.groups_path(sr)
        if issue_url and not gp.is_symlink() and gp.is_file():
            try:
                gdoc = json.loads(gp.read_text(encoding="utf-8"))
                if isinstance(gdoc, dict) and isinstance(gdoc.get("groups"), list):
                    changed = False
                    for g in gdoc["groups"]:
                        if isinstance(g, dict) and g.get("fingerprint") == fp:
                            g["issue_url"] = issue_url
                            changed = True
                    for g in gdoc.get("crossing") or []:
                        if isinstance(g, dict) and g.get("fingerprint") == fp:
                            g["issue_url"] = issue_url
                    if changed:
                        signals_mod._write_atomic(
                            gp, json.dumps(gdoc, indent=2, ensure_ascii=False) + "\n", mode=0o600
                        )
            except (OSError, ValueError):
                pass
    return sent_at


def send_issue(
    conf,
    state_root: Path,
    raw_fp: str,
    *,
    confirm: bool = False,
    draft_path: str | None = None,
    draft_sha256: str | None = None,
    dry_run: bool = False,
    user_root: Path | None = None,
    loome_root: Path = LOOME_ROOT,
) -> dict:
    """Send a confirmed feedback draft via `gh` or `glab` and record the issue link (§7, PV-5)."""
    sr = Path(state_root)
    fp = _clean_fp(raw_fp)
    pipe = pipeline_mod.status(conf, user_root=user_root)
    if pipe["stages"]["report"]["mode"] == "off":
        raise FeedbackError("report stage is off in pipeline configuration (PS-1)", "state")
    if not confirm:
        raise FeedbackError(
            "sending feedback outside the machine requires explicit --confirm after the person reviews the draft (PV-5)",
            "confirmation_required",
        )

    idx = _load_reports_index(sr)
    entry = idx.get(fp)
    if not isinstance(entry, dict):
        raise FeedbackError(f"no draft recorded for {fp!r}; run `feedback draft {fp}` first", "not_found")

    dpath = _resolve_draft_path(sr, draft_path, entry)
    body = dpath.read_text(encoding="utf-8")
    if not body.strip():
        raise FeedbackError(f"draft {dpath} is empty", "invalid")

    body_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    expected_sha = (draft_sha256.strip() if isinstance(draft_sha256, str) and draft_sha256.strip()
                    else entry.get("draft_sha256"))
    if expected_sha and body_sha != expected_sha:
        raise FeedbackError(
            f"draft {dpath} content changed since drafting (sha256 {body_sha[:12]} != {expected_sha[:12]}); "
            "review the updated file and pass --draft-sha256 or re-draft before sending",
            "invalid",
        )
    sent_shas = set(entry.get("sent_shas") or [])
    if entry.get("last_sent_sha256"):
        sent_shas.add(entry["last_sent_sha256"])
    if body_sha in sent_shas:
        raise FeedbackError(
            f"draft {dpath} (sha256 {body_sha[:12]}) was already sent; create a new draft for new occurrences",
            "state",
        )

    if _PLACEHOLDER_TOKEN in body:
        raise FeedbackError(
            f"draft {dpath} still contains unfilled placeholder {_PLACEHOLDER_TOKEN!r}; fill or remove it before sending",
            "invalid",
        )

    # PV-2/PV-3 defense-in-depth: refuse to send if unredacted secrets/emails/home paths appear in title or body.
    for lineno, line in enumerate(body.splitlines(), 1):
        kind = signals_mod.find_sensitive_data(line)
        if kind is not None:
            raise FeedbackError(
                f"draft {dpath}:{lineno} contains unredacted sensitive data ({kind}); redact before sending (PV-2)",
                "invalid",
            )

    # Always re-resolve destination live so switching report.destination to `local` after drafting blocks sending.
    dest = resolve_destination(
        conf, extension=entry.get("extension"), user_root=user_root, loome_root=loome_root,
    )
    provider = dest.get("provider")
    if dest.get("mode") == "local" or provider == "local":
        raise FeedbackError("report.destination is 'local'; nothing is sent outside the machine", "state")
    repo_slug = str(dest.get("repo") or "").strip()
    if provider not in ("github", "gitlab") or not repo_slug or repo_slug.startswith("-") or any(c.isspace() for c in repo_slug):
        raise FeedbackError(
            f"unsupported tracker destination {dest.get('url') or dest!r}; file manually or configure github/gitlab",
            "invalid",
        )

    existing_issue_url = entry.get("issue_url")
    if existing_issue_url is not None:
        existing_issue_url = str(existing_issue_url).strip()
        if not re.match(r"^https?://\S+$", existing_issue_url):
            raise FeedbackError(f"invalid recorded issue_url {existing_issue_url!r}", "invalid")

    title = str(entry.get("title") or "").strip() or body.splitlines()[0].lstrip("# ").strip() or f"loome feedback {fp}"
    title_kind = signals_mod.find_sensitive_data(title)
    if title_kind is not None:
        raise FeedbackError(
            f"draft title contains unredacted sensitive data ({title_kind}); redact before sending (PV-2)",
            "invalid",
        )

    if provider == "github":
        if existing_issue_url:
            cmd = ["gh", "issue", "comment", f"--body-file={dpath}", "--", existing_issue_url]
        else:
            cmd = ["gh", "issue", "create", f"--repo={repo_slug}", f"--title={title}", f"--body-file={dpath}"]
    else:
        if existing_issue_url:
            iid = _extract_gitlab_issue_iid(existing_issue_url)
            cmd = ["glab", "issue", "note", f"--repo={repo_slug}", f"--message={body}", "--", iid]
        else:
            cmd = ["glab", "issue", "create", f"--repo={repo_slug}", f"--title={title}", f"--description={body}", "--yes"]

    if dry_run:
        return {
            "fingerprint": fp,
            "dry_run": True,
            "action": "comment" if existing_issue_url else "create",
            "destination": dest,
            "draft_path": str(dpath),
            "draft_sha256": body_sha,
            "command": cmd,
        }

    # No usable CLI token: hand over to the GUI (the browser, where the person is signed in) instead of failing.
    gui_reason = _cli_unusable_reason(cmd[0], str(dest.get("host") or ""))
    if gui_reason:
        with signals_mod._feedback_lock(sr):
            cur_idx = _load_reports_index(sr)
            rec = dict(cur_idx.get(fp) or entry)
            rec["gui_pending_sha256"] = body_sha
            rec["gui_pending_netloc"] = str(dest.get("netloc") or dest.get("host") or "")
            rec["gui_pending_repo"] = _dest_slug(dest)
            cur_idx[fp] = rec
            _save_reports_index_locked(sr, cur_idx)
        return _gui_handoff(fp, dest, title, dpath, body_sha, existing_issue_url, gui_reason, body)

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    except FileNotFoundError as exc:
        raise FeedbackError(f"tracker CLI {cmd[0]!r} not found on PATH", "missing_cli") from exc
    except subprocess.SubprocessError as exc:
        raise FeedbackError(f"tracker CLI {cmd[0]!r} failed: {exc}", "external") from exc

    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout).strip()[:300]
        raise FeedbackError(f"{cmd[0]} exited {proc.returncode}: {err_msg}", "external")

    returned_url = _extract_tracker_url(proc.stdout, proc.stderr, host=str(dest.get("host") or "")) or (existing_issue_url or "")
    issue_url = existing_issue_url or returned_url
    sent_at = _record_sent(sr, fp, entry, issue_url, returned_url, existing_issue_url, dpath, body_sha)

    return {
        "fingerprint": fp,
        "action": "comment" if existing_issue_url else "create",
        "issue_url": issue_url,
        "comment_url": returned_url if existing_issue_url else None,
        "destination": dest,
        "draft_path": str(dpath),
        "draft_sha256": body_sha,
        "sent_at": sent_at,
    }


def record_gui(
    conf,
    state_root: Path,
    raw_fp: str,
    *,
    confirm: bool = False,
    issue_url: str | None = None,
    comment_url: str | None = None,
    user_root: Path | None = None,
    loome_root: Path = LOOME_ROOT,
) -> dict:
    """Record a draft the person filed in the browser (after `send` returned action gui), as a CLI send would."""
    sr = Path(state_root)
    fp = _clean_fp(raw_fp)
    if pipeline_mod.status(conf, user_root=user_root)["stages"]["report"]["mode"] == "off":
        raise FeedbackError("report stage is off in pipeline configuration (PS-1)", "state")
    if not confirm:
        raise FeedbackError("recording a sent report requires --confirm after the draft was filed", "confirmation_required")
    if bool(issue_url) == bool(comment_url):
        raise FeedbackError("pass exactly one of --issue-url or --comment-url", "usage")
    url = str(issue_url or comment_url).strip()
    entry = _load_reports_index(sr).get(fp)
    if not isinstance(entry, dict):
        raise FeedbackError(f"no draft recorded for {fp!r}; run `feedback draft {fp}` first", "not_found")
    dpath = _resolve_draft_path(sr, None, entry)
    body = dpath.read_text(encoding="utf-8")
    body_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    pending = entry.get("gui_pending_sha256")
    if not pending:
        raise FeedbackError(
            f"no GUI hand-over is pending for {fp!r}; run `feedback send {fp} --confirm` first (it returns action gui)",
            "state",
        )
    if body_sha != pending:
        raise FeedbackError(
            f"draft {dpath} changed since `feedback send` handed it over (sha256 {body_sha[:12]} != {str(pending)[:12]}); "
            "send the current draft again before recording",
            "state",
        )
    if body_sha in set(entry.get("sent_shas") or []) | {entry.get("last_sent_sha256")}:
        raise FeedbackError(f"draft {dpath} (sha256 {body_sha[:12]}) was already recorded as sent", "state")
    dest = resolve_destination(conf, extension=entry.get("extension"), user_root=user_root, loome_root=loome_root)
    if dest.get("provider") not in ("github", "gitlab") or not dest.get("repo"):
        raise FeedbackError("no github/gitlab destination to match the URL against", "state")
    slug = _dest_slug(dest)
    netloc = str(dest.get("netloc") or dest["host"]).lower()
    if (str(entry.get("gui_pending_netloc") or "").lower() != netloc
            or str(entry.get("gui_pending_repo") or "").lower() != slug.lower()):
        raise FeedbackError("the destination changed since `feedback send` handed the draft over; send again", "state")
    parts = urlsplit(url)
    path_re = rf"^/{re.escape(slug)}/{'(?:-/)?' if dest['provider'] == 'gitlab' else ''}issues/(\d+)/?$"
    m = re.match(path_re, parts.path, re.IGNORECASE)
    ok = (parts.scheme == (dest.get("scheme") or "https")
          and parts.netloc.rsplit("@", 1)[-1].lower() == netloc and m)
    if not ok:
        raise FeedbackError(f"{url!r} is not an issue of {_web_base(dest)}/{slug}", "invalid")
    existing = str(entry.get("issue_url") or "").strip() or None
    if comment_url and not existing:
        raise FeedbackError("--comment-url needs an issue already recorded for this fingerprint", "state")
    if issue_url and existing:
        raise FeedbackError("an issue is already recorded for this fingerprint; use --comment-url", "state")
    if existing and m.group(1) != re.search(r"/issues/(\d+)", existing).group(1):
        raise FeedbackError(f"{url!r} is not a comment on the recorded issue {existing}", "invalid")
    clean = f"{_web_base(dest)}{parts.path}"
    recorded_issue = existing or clean
    sent_at = _record_sent(sr, fp, entry, recorded_issue, url if existing else clean, existing, dpath, body_sha)
    return {
        "fingerprint": fp,
        "action": "comment" if existing else "create",
        "issue_url": recorded_issue,
        "comment_url": url if existing else None,
        "destination": dest,
        "draft_path": str(dpath),
        "draft_sha256": body_sha,
        "sent_at": sent_at,
        "via": "gui",
    }
