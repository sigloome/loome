"""Deterministic half of feedback reconciliation (docs/design/automatic-feedback-chain.md §6).

Collects signals from enabled sources, prunes >90d events (PV-4), rebuilds fingerprint groups,
creates/reopens telemetry intake items past threshold (with regression detection), runs mechanical
check transitions (`checks.sync`), flags stalled chains, records `<state-root>/feedback/last-reconcile.json`,
and returns `next_actions` filtered strictly by enabled stages (PS-1..PS-5).

Python standard library only; names no host tool.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace

from data import DataError, numbers
import checks as checks_mod
import decision_check
import findings as findings_mod
import intake as intake_mod
import pipeline as pipeline_mod
import signals as signals_mod

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]

LAST_RECONCILE_NAME = "last-reconcile.json"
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
    if root is not None:
        return str(Path(root).resolve())
    return "default"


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
    """Scan open iterations with decision_check and emit `decision_conflict` events."""
    try:
        iterations = db.q(kind="iteration")
    except DataError as exc:
        if exc.code == "uninitialized":
            return []
        raise
    events: list[dict] = []
    for it in iterations:
        if it["data"].get("status") in ("done", "cancelled", "released"):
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
                    "detail": f"iteration {it['alias']} linked to superseded decision {dec_name}",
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


def is_harness_group(group: dict) -> bool:
    """True when a signal group points at the harness (loome) rather than business code (§7)."""
    if group.get("kind") in ("permission", "nudge"):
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
    return SimpleNamespace(
        source=source,
        ref=ref,
        title=title,
        summary=summary,
        requester="reconcile",
        assignee=None,
        kind="bug" if source == "telemetry" else None,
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


def _should_touch_existing_intake(prev: dict, group: dict, *, reg_on: bool) -> bool:
    """True only when a new signal or a qualifying regression requires updating `prev`."""
    latest_ver = _group_latest_version(group)
    last_seen = group.get("last_seen")
    if prev.get("status") not in intake_mod.OPEN_STATES:
        if not reg_on:
            return False
        fixed_in = prev.get("fixed_in")
        if not (isinstance(fixed_in, str) and fixed_in.strip() and latest_ver):
            return False
        prior_versions = set(prev.get("seen_versions") or [])
        if prev.get("subject_version"):
            prior_versions.add(prev["subject_version"])
        if not intake_mod.Intake._is_newer_version(latest_ver, fixed_in, prior_versions):
            return False
        if intake_mod.Intake._is_older_time(last_seen, prev.get("fixed_in_at")):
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
            if d.get("no_check_reason") or d.get("manual"):
                continue
            if ck_since and not checks_mod._after_since(checks_mod._record_created_at(dec), ck_since):
                continue
            tokens = checks_mod._check_ident_keys(dec)
            if not (tokens & covered):
                stalled["decisions_without_checks"].append({
                    **numbers(dec), "id": dec["id"], "alias": dec["alias"],
                    "title": d.get("title"), "scopes": d.get("scopes", []),
                })

    # 2. Telemetry intake items whose work is merged/done but `fixed_in` was never recorded.
    if stages["regression"]["mode"] != "off" and stages["regression"]["provider"] != "external":
        for item in intake_items:
            if item.get("source") != "telemetry" or item.get("fixed_in"):
                continue
            st = item.get("status")
            done_linked = False
            if st == "done":
                done_linked = True
            elif st == "linked" and item.get("work_items"):
                done_linked = all(
                    (rec := _safe_get(db, wi)) is not None and (
                        rec["data"].get("status") in ("done", "released")
                        or rec["data"].get("phase") in ("merged", "released", "completed")
                    )
                    for wi in item["work_items"]
                )
            if done_linked:
                stalled["merged_without_fixed_in"].append({
                    **item.get("_numbers", {}), "id": item["_id"], "alias": item["_alias"],
                    "ref": item.get("ref"), "title": item.get("title"),
                })

    # 3. Backstop (§8.3): merged iteration without passing `checks` verdict when merge_check == enforce.
    if stages["merge_check"]["mode"] == "enforce":
        mc_since = stages["merge_check"].get("since")
        for it in db.q(kind="iteration"):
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
) -> dict:
    """Run the deterministic half of feedback reconciliation and persist last-reconcile.json."""
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days <= 0:
        raise FeedbackError("retention_days must be a positive integer (PV-4)", "usage")
    sr = Path(state_root)
    pipe = pipeline_mod.status(conf, user_root=user_root)
    stages = pipe["stages"]
    warnings: list[str] = list(pipe.get("warnings") or [])
    ts = (now_dt or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Signals stage (PV-1..PV-6, PS-1, PS-5).
    signals_summary = {"mode": stages["signals"]["mode"], "provider": stages["signals"]["provider"],
                       "collected": 0, "appended": 0, "pruned": 0}
    reusable_findings: list[dict] = []
    if stages["signals"]["mode"] != "off":
        if stages["signals"]["provider"] != "external":
            new_events: list[dict] = []
            # Personal sessions only when PV-1 consent is effective (and not bot/cloud, PV-6).
            if pipe["sessions"]["effective"]:
                new_events.extend(signals_mod.collect_transcript_events(
                    loome_root=loome_root or LOOME_ROOT,
                    env=env,
                    since_days=pipe["thresholds"]["window_days"],
                    user_root=user_root,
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
            if new_events:
                res = signals_mod.append_events(sr, new_events, retention_days=retention_days, now_dt=now_dt)
                signals_summary["appended"] = res["appended"]
                signals_summary["pruned"] = res["pruned"]["removed_events"]
            else:
                pruned = signals_mod.prune_events(sr, retention_days=retention_days, now_dt=now_dt)
                signals_summary["pruned"] = pruned["removed_events"]
        else:
            # PS-5: do not collect when external, but still enforce PV-4 90-day retention on local log.
            pruned = signals_mod.prune_events(sr, retention_days=retention_days, now_dt=now_dt)
            signals_summary["pruned"] = pruned["removed_events"]

    # 2. Grouping stage.
    grouping_summary = {"mode": stages["grouping"]["mode"], "total_groups": 0, "crossing": 0}
    groups_data: dict = {"groups": [], "crossing": []}
    if stages["grouping"]["mode"] != "off":
        evs = signals_mod.load_events(sr)
        groups_data = signals_mod.group_events(
            evs, thresholds=pipe["thresholds"], state_root=sr, now_dt=now_dt,
        )
        grouping_summary["total_groups"] = groups_data["total_groups"]
        grouping_summary["crossing"] = len(groups_data["crossing"])

    # 3. Intake & Regression stages.
    intake_needed = stages["intake"]["mode"] != "off" or stages["regression"]["mode"] != "off"
    rules = (intake_mod.load_rules(conf.rules_path)
             if intake_needed and getattr(conf, "rules_path", None) else None)
    intake_q = intake_mod.Intake(db, getattr(conf, "project", None), rules) if intake_needed else None
    existing_intake = intake_q.all() if intake_q is not None else []
    existing_by_fp = {
        i.get("ref"): i for i in existing_intake
        if i.get("source") == "telemetry" and isinstance(i.get("ref"), str)
    }

    intake_created: list[dict] = []
    intake_updated: list[dict] = []
    regressed_items: list[dict] = []

    if (intake_q is not None
            and stages["intake"]["mode"] != "off"
            and stages["intake"]["provider"] != "external"):
        reg_on = stages["regression"]["mode"] != "off" and stages["regression"]["provider"] != "external"
        groups_to_process: dict[str, dict] = {g["fingerprint"]: g for g in groups_data.get("crossing") or []}
        if reg_on:
            for g in groups_data.get("groups") or []:
                ref = f"fp:{g['fingerprint']}"
                prev = existing_by_fp.get(ref)
                if prev and prev.get("fixed_in") and prev.get("status") not in intake_mod.OPEN_STATES:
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
            out = intake_q.add(_add_intake_args(
                "telemetry", ref, title, summary,
                repos=g.get("repos") or [],
                received_at=g.get("last_seen"),
                subject_version=pass_ver,
            ))
            if out.get("regressed"):
                regressed_items.append(out)
            elif out.get("duplicate_ref"):
                intake_updated.append(out)
            else:
                intake_created.append(out)
        existing_intake = intake_q.all()
        existing_by_fp = {
            i.get("ref"): i for i in existing_intake
            if i.get("source") == "telemetry" and isinstance(i.get("ref"), str)
        }

    # 4. Decisions stage: in `suggest` mode, list in-force decisions lacking `scopes` (§2).
    decisions_without_scopes: list[dict] = []
    if stages["decisions"]["mode"] == "suggest":
        try:
            for dec in db.q(kind="decision"):
                d = dec["data"]
                if d.get("status") == "decided" and d.get("scope") != "person" and not d.get("scopes"):
                    decisions_without_scopes.append({
                        **numbers(dec), "id": dec["id"], "alias": dec["alias"], "title": d.get("title"),
                    })
        except DataError as exc:
            if exc.code != "uninitialized":
                raise

    # 5. Checks stage: mechanical transitions, orphans, Q1 probation, draft checks.
    checks_sync_res = {"checked": 0, "marked_suspect": [], "already_suspect": [],
                       "orphans": [], "probation_proposals": []}
    draft_checks: list[dict] = []
    derived_fps: set[str] = set()
    if stages["checks"]["mode"] != "off":
        checks_sync_res = checks_mod.sync(conf, db, now_dt=now_dt)
        try:
            for ck in db.q(kind="check"):
                if ck["data"].get("status") != "retired":
                    for raw_ref in ck["data"].get("derived_from") or []:
                        if isinstance(raw_ref, str) and raw_ref.startswith("fp:"):
                            derived_fps.add(raw_ref[3:])
                if ck["data"].get("status") == "draft":
                    draft_checks.append({
                        **numbers(ck), "id": ck["id"], "alias": ck["alias"],
                        "kind": ck["data"].get("kind"), "title": ck["data"].get("title"),
                        "needs_person_approval": bool(ck["data"].get("needs_person_approval")),
                    })
        except DataError as exc:
            if exc.code != "uninitialized":
                raise

    # Filter out reusable findings that already have a non-retired check derived from their fingerprint.
    pending_reusable_findings = [f for f in reusable_findings if f.get("fingerprint") not in derived_fps]

    # 6. Stalled chains (§6, §8.3).
    stalled = _stalled_chains(conf, db, pipe, intake_items=existing_intake)
    # Backstop (§8.3): merged iteration without merge_check -> open telemetry intake once.
    if (stalled["merged_without_merge_check"]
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
                f"Iteration {item['alias']} ({item.get('title')}) reached {item.get('phase')} without a passing checks verdict.",
            ))
            if not out.get("duplicate_ref"):
                intake_created.append(out)
                added_stalled = True
        if added_stalled:
            existing_intake = intake_q.all()

    # 7. Report stage candidates (harness groups past threshold without recorded issue_url).
    report_candidates: list[dict] = []
    if stages["report"]["mode"] != "off":
        for g in groups_data.get("crossing") or []:
            if is_harness_group(g) and not g.get("issue_url"):
                report_candidates.append({
                    "fingerprint": g["fingerprint"],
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
                                 "count": len(stalled["decisions_without_checks"]),
                                 "items": stalled["decisions_without_checks"]})
        if not checks_external and pending_reusable_findings:
            next_actions.append({"action": "derive_checks_from_findings", "stage": "checks",
                                 "count": len(pending_reusable_findings), "items": pending_reusable_findings})
    if stages["intake"]["mode"] == "suggest" and stages["intake"]["provider"] != "external":
        new_telemetry = [
            {**i.get("_numbers", {}), "id": i["_id"], "alias": i["_alias"], "ref": i.get("ref"), "title": i.get("title")}
            for i in existing_intake if i.get("source") == "telemetry" and i.get("status") == "new"
        ]
        if new_telemetry:
            next_actions.append({"action": "triage_telemetry_intake", "stage": "intake",
                                 "count": len(new_telemetry), "items": new_telemetry})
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

    pending_review_count = sum(a["count"] for a in next_actions)
    enabled_stages = {s: stages[s]["mode"] for s in pipeline_mod.STAGES if stages[s]["mode"] != "off"}

    result = {
        "at": ts,
        "preset": pipe["preset"]["id"],
        "enabled_stages": enabled_stages,
        "signals": signals_summary,
        "grouping": grouping_summary,
        "intake": {
            "mode": stages["intake"]["mode"],
            "created": intake_created,
            "updated": len(intake_updated),
            "regressed": regressed_items,
        },
        "checks": {
            "mode": stages["checks"]["mode"],
            "drafts": len(draft_checks),
            "marked_suspect": checks_sync_res["marked_suspect"],
            "already_suspect": checks_sync_res["already_suspect"],
            "orphans": checks_sync_res["orphans"],
            "probation_proposals": checks_sync_res["probation_proposals"],
        },
        "stalled": stalled,
        "report_candidates": report_candidates,
        "next_actions": next_actions,
        "pending_review_count": pending_review_count,
        "warnings": warnings,
    }

    # Persist `<state-root>/feedback/last-reconcile.json` scoped per project (preserving top-level `at` for doctor).
    proj_key = _project_key(conf)
    proj_entry = {
        "at": ts,
        "preset": pipe["preset"]["id"],
        "enabled_stages": enabled_stages,
        "pending_review_count": pending_review_count,
        "next_actions_summary": [
            {"action": a["action"], "stage": a["stage"], "count": a["count"]} for a in next_actions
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
        projects = existing_doc.get("projects")
        if not isinstance(projects, dict):
            projects = {}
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
