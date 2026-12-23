"""Stop control commands (docs/design/stop-control.md): report, rule proposals, watchdog, asks.

Standard library only. The stores and the classifier are `core/workflow/stops.py`; HITL items
are `core/handoff/hitl.py`. Nothing here applies a permission rule, edits a host settings file,
creates a scheduled task or sends a message: the commands print, and a person or the host's own
scheduled task acts.

Host-specific parts come from the single installed adapter that provides the port directory
`adapters/<host>/stops/` (core loads the files by path): `watchdog.json` names the session
states that mean "stopped but resumable", `*-task.md` are the prompt texts of scheduled tasks.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import sys
from collections import Counter
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
if str(LOOME_ROOT) not in sys.path:
    sys.path.insert(0, str(LOOME_ROOT))

from core.handoff import hitl  # noqa: E402
from core.workflow import failure_triage, stops as store, wake  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402
from data import Data, label  # noqa: E402

StopsError = store.StopsError
RESUME_CAP = 3           # consecutive resume messages for one session without a criterion newly met
ADAPTERS_ENV = "LOOME_ADAPTERS_ROOT"
TASKS = ("watchdog", "audit")
# HITL item type per gate (core/handoff/routing.py HITL_TYPES).
GATE_HITL_TYPE = {"acceptance": "acceptance_release", "outbound": "outbound_confirm", "decision": "clarification",
                  "decision_conflict": "clarification"}

# Approval-free spellings per audited prompt kind (core/skills/auditing-permission-prompts/references/rubric.md).
SPELLINGS = {
    "cd && git": "Use `git -C <dir> ...` instead of `cd <dir> && git ...`.",
    "cd ... git (compound)": "Use `git -C <dir> ...` as separate plain commands instead of a chain with `cd`.",
    "cd + compound": "Use absolute paths and separate simple commands instead of `cd <dir> && ...`.",
    "cd to variable path": "Use a literal absolute path instead of `cd $VAR`.",
    "path outside project": "Run one plain command per call with absolute paths; put multi-step shell work in a "
                            "scratchpad script run with `sh <script>`; for a loome state directory add it to the "
                            "host's sandbox writable roots.",
    "heredoc / inline script": "Write the script to a scratchpad file with the file-write tool and run `sh <file>` "
                               "or `python3 -I <file>`.",
    "brace/quote expansion": "Write the script to a scratchpad file and run it; pass literal arguments.",
    "command substitution": "Split into separate commands, or pass the value through a scratchpad file.",
    "multi-line command": "Put the lines in a scratchpad script and run `sh <script>`.",
    "shell loop": "Put the loop in a scratchpad script and run `sh <script>`.",
    "compound chain outside sandbox": "Split the chain: run preparation, build and tests sandboxed and escalate "
                                      "only the single step that needs it.",
    "wrapper binary (blocks prefix match)": "Invoke the target binary directly with literal arguments (no `env`, "
                                            "`timeout`, `xargs` wrapper).",
    "rm -rf (temp/rebuildable)": "Create fresh temp dirs with `mktemp -d`, use `trash`, or `rm -r` without `-f` "
                                 "inside exempt temp dirs; an install from before the rm guard needs a reinstall.",
}


# -- stops report -----------------------------------------------------------------------------------


def _family(cls: str) -> str:
    return cls.split(":", 1)[0] if cls else "uncertain"


def _percentile_95(sorted_vals: list[int]) -> int | float | None:
    if not sorted_vals:
        return None
    idx = min(len(sorted_vals) - 1, max(0, math.ceil(0.95 * len(sorted_vals)) - 1))
    return sorted_vals[idx]


def _is_persistent_record(rec: dict) -> bool:
    return any(
        k in rec for k in ("reminder_num", "max_reminders", "no_progress_streak",
                           "no_progress_limit", "checkpoint_only", "host_limit_hit")
    )


def report(sr: Path, *, days: int | None = None, issue: str | None = None, now: dt.datetime | None = None) -> dict:
    """Counts per issue and per cause from the stop records. Never prints message text (none is stored)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    known = store.load_issues(sr)
    labels = {alias: ref for ref, row in known.items() for alias in store.work_item_refs(row) if alias not in known}
    issue = labels.get(issue, issue)
    per_issue: dict[str, dict[str, Any]] = {}
    per_cause: Counter = Counter()
    total = 0
    filtered_recs: list[tuple[str, dict]] = []
    for rec in store.read_records(sr):
        cls = rec.get("class")
        if not isinstance(cls, str) or rec.get("channel") in ("resume", "bind"):
            continue
        if rec.get("rule") == "asked_this_turn":
            continue  # the turn end after an ask that was already counted
        if days is not None:
            age = store._age_s(rec.get("ts"), now)
            if age is None or age > days * 86400:
                continue
        ref = labels.get(rec.get("issue"), rec.get("issue")) or "(unbound)"
        if issue and ref != issue:
            continue
        total += 1
        filtered_recs.append((ref, rec))
        row = per_issue.setdefault(ref, {"done": 0, "hitl": 0, "avoidable": 0, "uncertain": 0,
                                         "would_bounce": 0, "bounced": 0, "by_cause": Counter()})
        fam = _family(cls)
        row[fam if fam in ("done", "hitl", "avoidable") else "uncertain"] += 1
        row["by_cause"][cls] += 1
        per_cause[cls] += 1
        if rec.get("would") == "bounce":
            row["would_bounce"] += 1
        if rec.get("decision") == "bounce":
            row["bounced"] += 1

    persistent_recs = [(ref, rec) for ref, rec in filtered_recs if _is_persistent_record(rec)]
    escalated_records = [
        (ref, rec, rec.get("stall_reason") or rec.get("rule") or rec.get("guard") or "unknown")
        for ref, rec in filtered_recs if rec.get("class") == "escalated:stalled"
    ]
    stalls_by_reason: Counter = Counter()
    for _ref, _rec, reason in escalated_records:
        stalls_by_reason[reason] += 1
    for ref, rec in persistent_recs:
        sreason = rec.get("stall_reason")
        if not sreason or rec.get("class") == "escalated:stalled":
            continue
        sess = rec.get("session")
        r_age = store._age_s(rec.get("ts"), now)
        matched_esc = any(
            eref == ref and erec.get("session") == sess and ereason == sreason
            and (r_age is None or (e_age := store._age_s(erec.get("ts"), now)) is None or abs(r_age - e_age) <= 10.0)
            for eref, erec, ereason in escalated_records
        )
        if not matched_esc:
            stalls_by_reason[str(sreason)] += 1

    bounced_persistent = [rec for _ref, rec in persistent_recs if rec.get("decision") == "bounce"]
    rem_vals = sorted(
        rec["reminder_num"] for rec in bounced_persistent
        if isinstance(rec.get("reminder_num"), int) and not isinstance(rec.get("reminder_num"), bool)
        and rec["reminder_num"] > 0
    )
    histogram = {str(k): v for k, v in sorted(Counter(rem_vals).items())}
    no_prog_hits = sum(
        1 for _ref, rec in persistent_recs
        if (isinstance(rec.get("no_progress_streak"), int) and rec["no_progress_streak"] > 0)
        or rec.get("stall_reason") == "no_progress_cap"
    )
    max_streak = max(
        (int(rec.get("no_progress_streak") or 0) for _ref, rec in persistent_recs),
        default=0,
    )
    configured_no_prog = sorted({
        int(rec["no_progress_limit"]) for _ref, rec in persistent_recs
        if isinstance(rec.get("no_progress_limit"), int) and not isinstance(rec.get("no_progress_limit"), bool)
    })
    configured_max_rem = sorted({
        int(rec["max_reminders"]) for _ref, rec in persistent_recs
        if isinstance(rec.get("max_reminders"), int) and not isinstance(rec.get("max_reminders"), bool)
    })
    persistent_telemetry = {
        "persistent_stops": len(persistent_recs),
        "reminders_issued": len(bounced_persistent),
        "checkpoint_only_reminders": sum(1 for rec in bounced_persistent if rec.get("checkpoint_only") is True),
        "stalls_total": sum(stalls_by_reason.values()),
        "stalls_by_reason": dict(sorted(stalls_by_reason.items())),
        "reminder_count_stats": {
            "min": rem_vals[0] if rem_vals else None,
            "avg": round(sum(rem_vals) / len(rem_vals), 2) if rem_vals else None,
            "p95": _percentile_95(rem_vals),
            "max": rem_vals[-1] if rem_vals else None,
            "histogram": histogram,
        },
        "no_progress_stats": {
            "hits": no_prog_hits,
            "max_streak": max_streak,
            "configured_limits_seen": configured_no_prog,
        },
        "configured_max_reminders_seen": configured_max_rem,
    }

    for ref, known_issue in known.items():  # a bound issue without criteria is listed even with no stop yet
        if not known_issue.get("criteria") and known_issue.get("sessions") and (not issue or ref == issue):
            per_issue.setdefault(ref, {"done": 0, "hitl": 0, "avoidable": 0, "uncertain": 0,
                                       "would_bounce": 0, "bounced": 0, "by_cause": Counter()})
    issues = {ref: {**row, "by_cause": dict(sorted(row["by_cause"].items())),
                    "no_criteria": ref in known and not known[ref].get("criteria")}
              for ref, row in sorted(per_issue.items())}
    cps = [c for c in store.list_checkpoints(sr, states=store.OPEN_CHECKPOINT_STATES)
           if not issue or c.get("ref") == issue]
    cp_summary = {
        "open": len(cps),
        "stalled": sum(1 for c in cps if c.get("state") == "stalled"),
        "replanning": sum(1 for c in cps if c.get("state") == "replanning"),
        "escalated_hitl": sum(1 for c in cps if c.get("state") == "escalated_hitl"),
        "refs": [c["ref"] for c in cps],
    }
    out = {"stops": total, "days": days, "modes": store.load_modes(sr), "issues": issues,
           "by_cause": dict(sorted(per_cause.items())), "coverage": coverage(sr, days=days, now=now),
           "work": store.work_rows(sr, ref=issue, include_done=True),
           "checkpoints": cp_summary,
           "persistent_telemetry": persistent_telemetry}
    out["text"] = render_report(out)
    return out


def coverage(sr: Path, *, days: int | None = None, now: dt.datetime | None = None) -> dict:
    """How many of the sessions seen stopping are bound, and by which source. A session counts once,
    by its latest stop; its source is that of the binding holding it now (`run`: an autopilot run
    found through the run store, which has no binding of its own)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    latest: dict[str, Any] = {}
    for rec in store.read_records(sr):
        if rec.get("channel") in ("resume", "bind") or not rec.get("session"):
            continue
        if days is not None:
            age = store._age_s(rec.get("ts"), now)
            if age is None or age > days * 86400:
                continue
        latest[rec["session"]] = rec.get("issue")
    source_of = {sid: store.binding_source(b) for issue in store.load_issues(sr).values()
                 for b in issue.get("sessions", []) for sid in b.get("ids", [])}
    by_source: Counter = Counter()
    for session, ref in latest.items():
        if ref:
            by_source[source_of.get(session, "run")] += 1
    bound = sum(by_source.values())
    total = len(latest)
    return {"sessions": total, "bound": bound, "unbound": total - bound,
            "unbound_share": round((total - bound) / total, 3) if total else None,
            "by_source": dict(sorted(by_source.items()))}


def render_report(r: dict) -> str:
    lines = [f"stops: {r['stops']}" + (f" (last {r['days']} days)" if r["days"] is not None else ""),
             "modes: " + ", ".join(f"{c}={m}" for c, m in r["modes"].items()),
             "issue\tdone\thitl\tavoidable\tuncertain\twould-bounce\tbounced"]
    for ref, row in r["issues"].items():
        lines.append(f"{ref}\t{row['done']}\t{row['hitl']}\t{row['avoidable']}\t{row['uncertain']}"
                     f"\t{row['would_bounce']}\t{row['bounced']}" + ("\tno criteria" if row.get("no_criteria") else ""))
        lines += [f"  {cls}\t{n}" for cls, n in row["by_cause"].items()]
    lines.append("by cause:")
    lines += [f"  {cls}\t{n}" for cls, n in r["by_cause"].items()]
    cov = r.get("coverage") or {}
    if cov.get("sessions"):
        lines.append(f"binding coverage: {cov['bound']} of {cov['sessions']} sessions bound, "
                     f"{cov['unbound']} unbound ({cov['unbound_share']:.0%})")
        lines += [f"  {src}\t{n}" for src, n in cov["by_source"].items()]
    cps = r.get("checkpoints") or {}
    if cps.get("open"):
        lines.append(f"checkpoints: {cps['open']} open ({cps.get('stalled', 0)} stalled)")
    pt = r.get("persistent_telemetry") or {}
    if pt.get("persistent_stops") or pt.get("stalls_total"):
        np = pt.get("no_progress_stats") or {}
        lines.append(
            f"persistent stops: {pt.get('persistent_stops', 0)}, reminders: {pt.get('reminders_issued', 0)} "
            f"(checkpoint_only: {pt.get('checkpoint_only_reminders', 0)}), stalls: {pt.get('stalls_total', 0)}, "
            f"no_progress_hits: {np.get('hits', 0)}"
        )
    return "\n".join(lines)


# -- permission-rule proposals ----------------------------------------------------------------------


def _audit_records(path: Path) -> list[dict]:
    p = Path(path).expanduser()
    if p.is_dir():
        p = p / "permissions.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except OSError as exc:
        raise StopsError(f"audit result not readable: {p} ({exc.strerror})", "usage") from exc
    except ValueError as exc:
        raise StopsError(f"audit result is not JSON: {p}", "usage") from exc
    records = data.get("records") if isinstance(data, dict) else None
    if not isinstance(records, list):
        raise StopsError(f"audit result has no `records` list: {p}", "usage")
    return [r for r in records if isinstance(r, dict)]


def _prefix(cmd: str) -> str:
    """A two-word literal prefix (binary and subcommand) a rule could match, else "".

    One word (an interpreter or a shell), a flag, a path or shell syntax in second place, or a
    prefix of a gated command class is no basis for a rule: the caller proposes the exact command.
    """
    toks = (cmd or "").split()
    if len(toks) < 2 or any(ch in t for t in toks[:2] for ch in "$`|;&<>(){}\"'=") \
            or toks[1].startswith(("/", "~", "-", ".")):
        return ""
    prefix = " ".join(toks[:2])
    return "" if store.gate_of_text(prefix + " ") else prefix


def proposals(audit: Path) -> dict:
    """One proposal per fixable prompt kind and host from an audit result. Applies nothing.

    Fixable is rubric level A or B; level C (human by design) produces none. A kind with a known
    approval-free spelling proposes that spelling; any other proposes the narrowest allow rule the
    records support: the exact tools, or the most frequent literal command prefix.
    """
    groups: dict[tuple[str, str], list[dict]] = {}
    kept = Counter()
    for r in _audit_records(audit):
        risk = r.get("risk")
        if risk in ("A", "B") and r.get("kind"):
            groups.setdefault((str(r.get("host") or "unknown"), str(r["kind"])), []).append(r)
        elif risk == "C":
            kept[str(r.get("host") or "unknown")] += 1
    out = []
    for (host, kind), recs in groups.items():
        item: dict[str, Any] = {"host": host, "kind": kind, "risk": sorted({r["risk"] for r in recs})[-1],
                                "count": len(recs), "status": "proposed"}
        if kind in SPELLINGS:
            item["fix"] = "spelling"
            item["spelling"] = SPELLINGS[kind]
        else:
            item["fix"] = "rule"
            tools = Counter(str(r.get("tool")) for r in recs if r.get("tool"))
            prefixes = Counter(p for p in (_prefix(str(r.get("cmd") or "")) for r in recs
                                           if r.get("tool_kind") == "shell") if p)
            commands = Counter(str(r["cmd"]) for r in recs if r.get("tool_kind") == "shell" and r.get("cmd")
                               and not store.gate_of_text(str(r["cmd"])))
            if prefixes:
                prefix, n = prefixes.most_common(1)[0]
                item["rule"] = {"allow": "command_prefix", "value": prefix, "covers": n}
            elif commands:
                command, n = commands.most_common(1)[0]
                item["rule"] = {"allow": "exact_command", "value": command, "covers": n}
            elif tools and not any(r.get("tool_kind") == "shell" for r in recs):
                item["rule"] = {"allow": "tool", "value": sorted(tools), "covers": len(recs)}
            else:  # only gated command classes were seen: nothing safe to allow
                item["fix"] = "none"
                item["rule"] = {"allow": None, "value": None, "covers": 0}
            item["rule"]["syntax"] = f"see adapters/{host}/permission_audit/guide.md for this host's rule syntax and file"
        out.append(item)
    out.sort(key=lambda p: (-p["count"], p["host"], p["kind"]))
    return {"proposals": out, "kept_human": dict(sorted(kept.items())),
            "note": "proposals only: nothing was written to any settings file; the user approves each one"}


# -- watchdog ---------------------------------------------------------------------------------------


def _adapter_file(name: str, adapters_root: Path | None = None) -> Path:
    root = Path(adapters_root) if adapters_root else Path(os.environ.get(ADAPTERS_ENV) or LOOME_ROOT / "adapters")
    found = sorted(p for p in root.glob(f"*/stops/{name}") if p.is_file())
    if len(found) != 1:
        names = ", ".join(str(p) for p in found) or "(none installed)"
        raise StopsError(f"expected exactly one adapter file stops/{name}, found: {names}; set {ADAPTERS_ENV}", "invalid")
    return found[0]


def _watchdog_config(adapters_root: Path | None = None) -> Any:
    return json.loads(_adapter_file("watchdog.json", adapters_root).read_text(encoding="utf-8"))


def resumable_states(adapters_root: Path | None = None) -> set[str]:
    data = _watchdog_config(adapters_root)
    states = data.get("resumable_states") if isinstance(data, dict) else None
    if not isinstance(states, list) or not all(isinstance(s, str) for s in states):
        raise StopsError("stops/watchdog.json needs a `resumable_states` list", "invalid")
    return set(states)


def task_prompt(name: str, adapters_root: Path | None = None) -> dict:
    """The prompt text of a host scheduled task. Printed only; the user creates the task."""
    if name not in TASKS:
        raise StopsError(f"unknown task {name!r}; expected: {', '.join(TASKS)}", "usage")
    text = _adapter_file(f"{name}-task.md", adapters_root).read_text(encoding="utf-8")
    text = text.replace("@DELIVERY@", str(HERE / "delivery.py")).replace(
        "@AUDIT@", str(LOOME_ROOT / "core/skills/auditing-permission-prompts/scripts/audit.py"))
    return {"task": name, "prompt": text,
            "note": "printed only: create the scheduled task and set its permission mode yourself"}


def resume_message(issue: dict) -> str:
    left = store.unmet(issue)
    lines = [f"Resume issue {issue['ref']}: this session stopped before the issue was done and no HITL item is open."]
    if left:
        lines.append("Unmet acceptance criteria:")
        lines += [f"- {c['id']}: {c['text']}" for c in left]
    if (issue.get("work") or {}).get("handed_off"):
        lines.append("The work was handed off. Check the executor first. If it still "
                     "runs, record the same handoff again with `stops progress`. If not, dispatch it again.")
    lines.append("Read `git status`, then continue from the next ready step. Stop only when every criterion is met, "
                 "or at a hard HITL gate with the question declared as `[hitl:<gate>]`. "
                 "This message approves nothing: a step that needs the user's approval still needs it.")
    return "\n".join(lines)


def _parse_states(pairs: list[str]) -> dict[str, str]:
    out = {}
    for p in pairs or []:
        sid, sep, state = p.partition("=")
        if not sep or not sid.strip() or not state.strip():
            raise StopsError(f"--session expects ID=STATE, got {p!r}", "usage")
        out[sid.strip()] = state.strip()
    return out


# Uncertain stops that put a question to someone; the others (no text, a named command, an
# unbound or not-ready issue) do not wait on the user.
WAITING_UNCERTAIN = ("uncertain:question", "uncertain:relayed_question", "uncertain:app_action")


def watchdog(sr: Path, sessions: list[str], *, mark: bool = False, adapters_root: Path | None = None,
             now: dt.datetime | None = None) -> dict:
    """Bound sessions that should be running but are stopped, each with its resume message.

    `sessions` are `ID=STATE` pairs from the host's session list. A session is listed when its
    issue is ready, not done, not paused and has no open HITL item, its state is one the adapter
    calls resumable, its last recorded stop is not a gate, an unclassified stop or an ask that reached the user, and fewer than
    RESUME_CAP resume messages went out since a criterion was last met. Everything else is in
    `skipped` with the reason. `mark` records the listed resumes (for the cap).
    """
    states = _parse_states(sessions)
    resumable = resumable_states(adapters_root)
    records = store.read_records(sr)
    out: dict[str, Any] = {"resume": [], "skipped": []}
    for ref, issue in sorted(store.load_issues(sr).items()):
        met = sum(1 for c in issue.get("criteria", []) if c.get("met"))
        open_items = None
        for b in issue.get("sessions", []):
            ids = [x for x in ([b.get("desktop_session")] + list(b.get("ids") or [])) if x]
            target = next((i for i in ids if i in states), ids[0] if ids else None)
            if target is None:
                continue  # bound by directory only and never seen: nothing to send to

            def skip(reason: str, _target=target) -> None:
                out["skipped"].append({"issue": ref, "session": _target, "reason": reason})

            if not store.owns_work(issue, b):
                skip("not_owner")
            elif (issue.get("work") or {}).get("gate"):
                skip("waiting_on_user")
            elif store.is_done(issue):
                skip("done")
            elif issue.get("paused"):
                skip("paused")
            elif issue.get("status") != "ready":
                skip("not_ready")
            elif target not in states:
                skip("state_unknown")
            elif states[target] not in resumable:
                skip(f"state_{states[target]}")
            else:
                try:
                    if store.managed_run(sr, target, {"binding": b}):
                        skip("managed_run")
                        continue
                except StopsError:
                    skip("scheduler_unknown")
                    continue
                if open_items is None:
                    open_items = store.open_items_for(sr, issue)
                refs = store.work_item_refs(issue)
                mine = [r for r in records if r.get("issue") in refs and r.get("session") in ids]
                last_stop = next((r for r in reversed(mine) if r.get("channel") not in ("resume", "bind")), None)
                last_cls = str((last_stop or {}).get("class") or "")
                resumes = [r for r in mine if r.get("channel") == "resume"]
                since = max([str(issue.get("updated_at") or ""), *(str(r.get("ts") or "") for r in resumes[-1:])])
                silent = store.handoff_silent(issue, since, now)
                quiet = (last_cls in ("uncertain:other_turn", "uncertain:handed_off")
                         or any(store.awaiting_work(sr, i) or store.handed_off(sr, i) for i in ids))
                streak = 0
                for r in reversed(resumes):
                    if r.get("met") != met:
                        break
                    streak += 1
                if open_items:
                    skip("open_hitl_item")
                elif quiet and not silent:
                    skip("other_turn" if silent is None else "handed_off")
                elif b.get("auto") and last_stop is None:
                    skip("no_stop_recorded")  # bound automatically and never seen stopping: not ours to wake
                elif (last_cls.startswith("hitl:") or last_cls in WAITING_UNCERTAIN
                      or (last_stop or {}).get("rule") == "asked_this_turn"):
                    skip("waiting_on_user")
                elif streak >= RESUME_CAP:
                    skip("resume_cap")
                else:
                    out["resume"].append({"issue": ref, "session": target, "state": states[target],
                                          "unmet": [c["id"] for c in store.unmet(issue)],
                                          "message": resume_message(issue)})
                    if mark:
                        store.append_record(sr, {"ts": store.now_iso(now), "channel": "resume", "class": "resume",
                                                 "issue": ref, "session": target, "met": met})
    out["note"] = "listed only: the scheduled task sends each message to its session"
    return out


def precheck(sr: Path, *, db: str | None = None, adapters_root: Path | None = None) -> dict:
    """{blocked, resume_cap}: `blocked` only when a watchdog run could not resume anything, whatever
    state the host's session list reports, so every bound session the list can report counts as
    resumable (`listed_id_prefix`: how its ids begin; without it, any id). Records no resume. Raises when that cannot be told; the caller then lets the run start."""
    if store.index_stale(sr):  # the run being skipped would refresh it, which can give an issue its criteria
        refresh_index(sr, index_records(Data(db)))
    state = sorted(resumable_states(adapters_root))[0]
    prefix = _watchdog_config(adapters_root).get("listed_id_prefix", "")
    if not isinstance(prefix, str):
        raise StopsError("stops/watchdog.json `listed_id_prefix` must be a string", "invalid")
    ids = [i for issue in store.load_issues(sr).values() for b in issue["sessions"]
           for i in (b.get("desktop_session"), *(b.get("ids") or [])) if i and i.startswith(prefix)]
    out = watchdog(sr, [f"{i}={state}" for i in ids], adapters_root=adapters_root)
    unsure = any(s["reason"] == "scheduler_unknown"
                 or (s["reason"] == "state_unknown" and s["session"].startswith(prefix)) for s in out["skipped"])
    return {"blocked": not out["resume"] and not unsure,
            "resume_cap": sorted({s["issue"] for s in out["skipped"] if s["reason"] == "resume_cap"})}


# -- automatic binding: the issue index and the backfill ---------------------------------------------


def index_entries(records: list[dict]) -> list[dict]:
    """Index entries from the record store's work_item records: the keys a branch or worktree can
    carry (number, alias, legacy refs), the work folder, the record's own acceptance criteria."""
    merged: dict[str, dict] = {}
    by_id = {r["id"]: r for r in records or [] if r.get("id") and r.get("kind") == "work_item"}
    for rec in records or []:
        data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
        ref = rec.get("full_number") or rec.get("number") or rec.get("alias")
        if not ref:
            continue
        data = {**{k: rec[k] for k in ("status", "workdir", "acceptance", "legacy") if k in rec}, **data}
        keys = [k for k in [ref, rec.get("alias"), *(data.get("legacy") or [])]
                if isinstance(k, str) and k]
        status = data.get("status")
        if status not in store.CLOSED_STATUSES:
            seen: set[str] = {rec["id"]} if rec.get("id") else set()
            pid = data.get("parent")
            while pid and pid not in seen:
                seen.add(pid)
                prec = by_id.get(pid)
                if not prec:
                    break
                pdata = prec.get("data") or {}
                pstatus = pdata.get("status")
                if pstatus in store.CLOSED_STATUSES:
                    status = pstatus
                    break
                pid = pdata.get("parent")
        entry = {"ref": ref, "id": rec.get("id"), "keys": sorted(set(keys)), "workdir": data.get("workdir"),
                 "acceptance": data.get("acceptance") or [], "status": status, "kind": rec.get("kind")}
        first = merged.get(ref)
        if first is None:
            merged[ref] = entry
            continue
        merged[ref] = {**first, "keys": sorted(set(first["keys"]) | set(entry["keys"])),
                       "workdir": first.get("workdir") or entry.get("workdir"),
                       "acceptance": first.get("acceptance") or entry.get("acceptance") or []}
    return list(merged.values())


def index_records(db) -> list[dict]:
    """The records the index is built from: unified work_item records."""
    return list(db.q(kind="work_item", limit=2000) or [])


def refresh_index(sr: Path, records: list[dict]) -> dict:
    data = store.save_index(sr, index_entries(records))
    return {"issues": len(data["issues"]), "at": data["at"], **store.sync_from_index(sr)}


def _transcript_ports(adapters_root: Path | None = None) -> list:
    """The installed adapters' transcripts ports (`adapters/<host>/transcripts/transcripts.py`) that
    can list sessions: `discover_transcripts(env, since_days=)` and `describe(path)`."""
    import importlib.util  # noqa: PLC0415
    root = Path(adapters_root) if adapters_root else Path(os.environ.get(ADAPTERS_ENV) or LOOME_ROOT / "adapters")
    ports = []
    for path in sorted(root.glob("*/transcripts/transcripts.py")):
        spec = importlib.util.spec_from_file_location(f"loome_stops_transcripts_{path.parent.parent.name.replace('-', '_')}", path)
        try:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except Exception:  # noqa: BLE001 - a port that does not load lists no sessions
            continue
        if hasattr(mod, "discover_transcripts") and hasattr(mod, "describe"):
            ports.append(mod)
    return ports


def _session_ports(adapters_root: Path | None = None) -> list:
    """The installed adapters' session-family ports (`adapters/<host>/stops/sessions.py`):
    `sessions(env, since_days=)` and `lineage(listed, env)`."""
    import importlib.util  # noqa: PLC0415
    root = Path(adapters_root) if adapters_root else Path(os.environ.get(ADAPTERS_ENV) or LOOME_ROOT / "adapters")
    ports = []
    for path in sorted(root.glob("*/stops/sessions.py")):
        spec = importlib.util.spec_from_file_location(f"loome_stops_sessions_{path.parent.parent.name.replace('-', '_')}", path)
        try:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except Exception:  # noqa: BLE001 - a port that does not load knows no family
            continue
        if hasattr(mod, "sessions") and hasattr(mod, "lineage"):
            ports.append(mod)
    return ports


def host_env(name: str, adapters_root: Path | None = None, env: dict | None = None) -> str | None:
    """The value of the environment variable an adapter names in `stops/shapes.json` under `name`
    (`session_id_env`, `session_list_id_env`): how a command learns which session calls it."""
    return next(iter(store.host_values(name, adapters_root, env)), None)


def declare(sr: Path, key: str, *, adapters_root: Path | None = None, env: dict | None = None) -> dict:
    """`stops bind <issue>` with no session named: the calling session declares its own issue."""
    res = store.declare(sr, key, session=host_env("session_id_env", adapters_root, env),
                        listed=host_env("session_list_id_env", adapters_root, env))
    store.append_record(sr, {"ts": store.now_iso(), "host": "cli", "session": host_env("session_id_env", adapters_root, env),
                             "issue": res["ref"], "channel": "bind", "class": "bind:declared", "rule": "declared",
                             "no_criteria": bool(res.get("no_criteria"))})
    return res


def _work_item(db, ref, project, *, parent=False):
    record = db.get(ref)
    fields = record["data"]
    if record["kind"] != "work_item":
        raise StopsError("track a work item (kind=work_item)", "usage")
    if fields.get("status") in store.CLOSED_STATUSES or record.get("conflicts"):
        raise StopsError(f"{ref} is closed or in conflict; check its current record")
    if project and fields.get("project") not in (None, project):
        raise StopsError(f"{ref} belongs to another project; run from its project directory")
    return record


def _summary(issue):
    """Expose structured progress, never private session IDs, case labels or evidence."""
    work = issue["work"]
    steps = list(work["pending"].values())
    return {"stage": work["stage"], "gate": work.get("gate"), "needs_fix": steps.count("fix"),
            "needs_retest": steps.count("retest"), "remaining": [c["id"] for c in store.unmet(issue)]}


def _reconcile(issues, item, project, *, renames: list[tuple[str, str]] | None = None):
    """Resolve by immutable ID before using a record's current display number."""
    ref = label(item)
    previous = next((key for key, row in issues.items() if row.get("work", {}).get("id") == item["id"]), None)
    if previous and previous != ref:
        store.move_work(issues, previous, ref)
        if renames is not None:
            renames.append((previous, ref))
    issue = issues.get(ref) or {}
    work = issue.get("work")
    if work and (work["id"] != item["id"] or (project and work.get("project") not in (None, project))):
        raise StopsError(f"{ref} has another identity or project; check the original binding")
    if item["data"].get("session_progress") != (_summary(issue) if work else None):
        raise StopsError(f"{ref} progress differs from this machine; restore the original state before resuming")
    acceptance = item["data"].get("acceptance")
    if work and (acceptance or not work.get("local_checks")):
        if store.normalize_criteria(acceptance) != store.normalize_criteria(issue["criteria"]):
            raise StopsError(f"{ref} acceptance criteria changed; reconcile the current checks before continuing")
        work["local_checks"] = False
    if work:
        work.pop("closed", None)  # The caller has checked the current record and checks its parent before saving.
    return issue.get("criteria")


def _next_step(work, role):
    if work.get("gate"):
        return "Wait for the gate to clear, then record working with resolution evidence."
    if role == "report":
        return "Report scope only. Record done with the report as evidence. Do not repair."
    failed = "stops progress REF --session S --stage failed --case ID --evidence PROOF"
    if role == "worker":
        return f"SF-3: log each failure with {failed} before returning findings. Execute assigned repairs only. The owner records fixed, passed and done."
    return (f"SF-3: record any failure, including a delegate's, with {failed} before repairs. "
            "For the same ID record fixed, then passed after retest. Verify all criteria before done.")


def session_work(sr, db, project, args):
    """Use the record store for identity, and the existing private stop store for session state."""
    session = store.work_session(sr, args.session)
    handoff = args.stcmd == "progress" and args.stage in store.HANDOFF_STAGES
    renames: list[tuple[str, str]] = []
    with store.edit_work(sr, session, dry_run=args.dry_run, handoff=handoff) as issues:
        held = store.lookup(sr, session, learn=False)
        if store.managed_run(sr, session, held):
            raise StopsError("the scheduler owns this run; use its existing issue")
        if args.stcmd == "progress":
            item = _work_item(db, args.work_item, project)
            _reconcile(issues, item, project, renames=renames)
            if item["data"].get("parent"):
                _work_item(db, item["data"]["parent"], project, parent=True)
            result = store.progress(issues, label(item), item["id"], session, args)
        else:
            item, result = _register(db, project, session, held, issues, args, renames=renames)
            if not item:
                return result
        issue = issues[result["ref"]]
        if args.stcmd == "track":
            result["next"] = _next_step(issue["work"], args.role)
        summary = _summary(issue)
        if not args.dry_run and summary != item["data"].get("session_progress"):
            db.update(item["id"], {"session_progress": summary}, expect_rev=item["rev"])
        if not args.dry_run:
            for prev, new_ref in renames:
                store.rename_checkpoint_and_stall(sr, prev, new_ref)
            if args.stcmd == "progress" and args.stage == "done":
                store.resolve_checkpoint(sr, result["ref"], note="completed via stops progress --stage done", _locked=True)
            elif (args.stcmd == "progress" and args.stage in store.HANDOFF_STAGES
                    and any(getattr(args, k, None) for k in ("handle", "retry_condition", "queued_ref"))):
                existing_cp = store.read_checkpoint(sr, result["ref"], fail_open=True) or {}
                handles = list(existing_cp.get("handles") or [])
                entry: dict[str, Any] = {"stage": args.stage, "at": store.now_iso()}
                if getattr(args, "handle", None):
                    entry["handle"] = args.handle.strip()
                if getattr(args, "retry_condition", None):
                    entry["retry_condition"] = args.retry_condition.strip()
                if getattr(args, "queued_ref", None):
                    entry["queued_ref"] = args.queued_ref.strip()
                handles.append(entry)
                store.write_checkpoint(
                    sr, result["ref"], session=session,
                    state=existing_cp.get("state") or "active",
                    incomplete=bool(existing_cp.get("incomplete", False)),
                    needs_replan=bool(existing_cp.get("needs_replan", False)),
                    summary=existing_cp.get("summary") or args.evidence.strip(),
                    handles=handles[-20:],
                    _locked=True,
                )
        return result


def _register(db, project, session, held, issues, args, *, renames: list[tuple[str, str]] | None = None):
    if (args.parent and args.work_item) or (args.role == "worker" and not args.work_item):
        raise StopsError("use --parent only with --title and --role worker only with --work-item", "usage")
    item = _work_item(db, args.work_item, project) if args.work_item else None
    if held and (not item or (label(item) != held["issue"]["ref"]
                              and item["id"] != held["issue"].get("work", {}).get("id"))):
        old = held["issue"]
        work = old.get("work") or {}
        if (store.binding_source(held.get("binding") or {}) == "hand"
                or (work.get("owner") == session and not store.is_done(old))):
            if not item and work.get("title") == (args.title or "").strip():
                item = _work_item(db, work["id"], project)
                parent = _work_item(db, args.parent, project, parent=True) if args.parent else None
                if item["data"].get("parent") != (parent and parent["id"]):
                    raise StopsError("this title belongs to another task; use --work-item with its exact ref")
            else:
                raise StopsError(f"this session already owns {old['ref']}; finish it or use a separate session")
    parent_ref = args.parent or (item and item["data"].get("parent"))
    parent = _work_item(db, parent_ref, project, parent=True) if parent_ref else None
    prior = _reconcile(issues, item, project, renames=renames) if item else None
    existing = item and (item["data"].get("acceptance") or prior)
    supplied = store.normalize_criteria(args.criterion)
    criteria = store.normalize_criteria(existing) if isinstance(existing, list) else []
    if supplied and criteria and supplied != criteria:
        raise StopsError("the record has different criteria; use --work-item alone or create a child with --parent")
    criteria = criteria or supplied
    if not criteria or len(supplied) != len(args.criterion):
        raise StopsError("use --criterion for each acceptance check when the work item has none", "usage")
    if not item:
        title = args.title.strip()
        if not title or len(title) > 240:
            raise StopsError("give a nonempty --title of at most 240 characters", "usage")
        wi_type = "task" if parent else "feature"
        fields = {
            "title": title,
            "type": wi_type,
            "status": "in_progress",
            "visibility": "shared",
            "acceptance": [c["text"] for c in criteria],
        }
        if parent:
            fields["parent"] = parent["id"]
            project = parent["data"].get("project") or project
        if project:
            fields["project"] = project
        if args.dry_run:
            return None, {"dry_run": True, "create": "work_item", "data": fields}
        # Deterministic on retry, without exporting a raw session ID to the project.
        # A new cycle can repeat a completed title. Preserve the key across retries of this cycle.
        completed = [w["id"] for i in issues.values() if (w := i.get("work")) and w["owner"] == session
                     and (store.is_done(i) or w.get("closed"))]
        identity = json.dumps([session, project, fields.get("parent"), title, sorted(completed)], ensure_ascii=False)
        key = "session-work-" + hashlib.sha256(identity.encode()).hexdigest()
        db.ensure()
        rec = db.add("work_item", fields, op_id=key, key=key)["record"]
        item = _work_item(db, rec["id"], project)
        _reconcile(issues, item, project, renames=renames)
    return item, store.track(issues, label(item), item, label(parent) if parent else None, session,
                             args.role, criteria, project=project, dry_run=args.dry_run)


def backfill(sr: Path, *, days: int = 3, adapters_root: Path | None = None, env: dict | None = None) -> dict:
    """Bind the sessions that already exist (the hosts' transcripts of the last `days` days) the way
    a new session is bound: by its own directory and branch, else by the issue key in its first
    prompt, else by the session it was started from. Returns counts by source and, per reason,
    how many stayed unbound."""
    env = os.environ if env is None else env
    out: dict[str, Any] = {"sessions": 0, "already_bound": 0, "bound": 0, "unbound": 0}
    by_via: Counter = Counter()
    by_source: Counter = Counter()
    bound_refs: set[str] = set()
    pending: dict[str, str] = {}  # session -> why it is still unbound

    def took(session: str, res: dict) -> None:
        kind = res["via"] if res.get("via") in ("inherited", "prompt_key") else "auto"
        store.append_record(sr, {"ts": store.now_iso(), "host": "backfill", "session": session, "issue": res["ref"],
                                 "channel": "bind", "class": f"bind:{kind}", "rule": res["via"],
                                 "no_criteria": bool(res.get("no_criteria"))})
        by_via[res["via"]] += 1
        by_source[kind] += 1
        bound_refs.add(res["ref"])
        pending.pop(session, None)

    for port in _transcript_ports(adapters_root):
        try:
            paths = port.discover_transcripts(env, since_days=days)
        except Exception:  # noqa: BLE001 - one host's port failing does not stop the others
            continue
        for path in paths:
            try:
                meta = port.describe(path)
            except Exception:  # noqa: BLE001 - an unreadable transcript is one unbound session
                meta = {}
            session, cwd = meta.get("session_id"), meta.get("cwd")
            out["sessions"] += 1
            if not session:
                pending[f"unreadable:{path}"] = "unreadable"
                continue
            if store.lookup(sr, session, cwd, learn=True):
                out["already_bound"] += 1
                continue
            res = store.auto_bind(sr, session, cwd, branch=meta.get("git_branch"))
            if not res["bound"] and hasattr(port, "first_prompt"):
                try:
                    hit = store.prompt_key(sr, port.first_prompt(path))
                except Exception:  # noqa: BLE001 - an unreadable prompt is no key
                    hit = {}
                if hit.get("ref"):
                    res = store.bind_as(sr, session, hit["ref"], "prompt_key")
            if res["bound"]:
                took(session, res)
            else:
                pending[session] = res["reason"]
    # Inheritance: a session still unbound takes the issue of the nearest bound session it was started from.
    for port in _session_ports(adapters_root):
        try:
            entries = [e for e in port.sessions(env, since_days=days) if isinstance(e, dict)]
        except Exception:  # noqa: BLE001
            continue
        for e in entries:  # the list id of an already bound session, for the watchdog
            if e.get("session") and e.get("listed"):
                found = store.lookup(sr, e["session"], None, learn=False)
                if found and found["via"] == "session":
                    store.note_listed_id(sr, found["issue"]["ref"], e["session"], e["listed"])
        for _ in range(8):  # parents before children, however the list is ordered
            progressed = False
            for e in entries:
                session = e.get("session")
                if not session or session not in pending:
                    continue
                for parent in port.lineage(e.get("listed"), env):
                    found = store.lookup(sr, parent.get("session"), None, learn=False, listed=parent.get("listed"))
                    by_run = found and (found["via"] == "run_store"
                                        or str((found.get("binding") or {}).get("auto") or "").startswith("run_"))
                    if found and not by_run:
                        took(session, store.bind_as(sr, session, found["issue"]["ref"], "inherited",
                                                    desktop_session=e.get("listed")))
                        progressed = True
                        break
            if not progressed:
                break
    issues = store.load_issues(sr)
    out["bound"] = sum(by_source.values())
    out["unbound"] = len(pending)
    out["bound_by_source"] = dict(sorted(by_source.items()))
    out["bound_by_via"] = dict(sorted(by_via.items()))
    out["unbound_by_reason"] = dict(sorted(Counter(pending.values()).items()))
    out["issues"] = sorted(bound_refs)
    out["no_criteria"] = sorted(r for r in bound_refs if not issues.get(r, {}).get("criteria"))
    return out


# -- HITL items for an issue --------------------------------------------------------------------------


def ask(sr: Path, ref: str, *, gate: str, title: str, body: str = "", choices: list[str] | None = None,
        recommended: str | None = None, notify_ctx: dict | None = None) -> dict:
    """Open a hard-gate HITL item for an issue, so its stop is a legal `hitl` stop that does not
    block the issue's independent work. A hard gate's default at any deadline is "do not"."""
    if gate not in store.GATES or gate in ("open_item", "other"):
        raise StopsError(f"unknown gate {gate!r}; expected one of: "
                         f"{', '.join(g for g in store.GATES if g not in ('open_item', 'other'))}", "usage")
    store._issue(store.load_issues(sr), ref)  # the issue must be known
    item = hitl.open_item(
        sr, hitl_type=GATE_HITL_TYPE.get(gate, "permission_admin"), title=title, body=body, choices=choices or [],
        recommended=recommended, urgency="normal", gate=gate, hard_gate=True,
        origin={"kind": hitl.ORIGIN_RECORD, "record_kind": "work_item", "ref": ref})
    if notify_ctx is not None:
        try:
            hitl.notify(sr, item["id"], **notify_ctx)
        except Exception:  # noqa: BLE001 - an outlet problem never loses the item
            pass
    return {"item": item["id"], "issue": ref, "gate": gate, "title": item["title"]}


# -- checkpoints ------------------------------------------------------------------------------------


def _resolve_checkpoint_ref(sr: Path, a, db=None) -> tuple[str, str | None]:
    explicit = (getattr(a, "work_item", None) or getattr(a, "issue", None) or "").strip()
    session = (getattr(a, "session", None) or host_env("session_id_env") or "").strip() or None
    if explicit:
        issues = store.load_issues(sr)
        if explicit in issues:
            return explicit, session
        for ref, row in issues.items():
            if explicit in store.work_item_refs(row):
                return ref, session
        if db is not None:
            try:
                return label(db.get(explicit)), session
            except Exception:  # noqa: BLE001 - ref need not exist in Data store yet
                pass
        return explicit, session
    if session:
        found = store.lookup(sr, session, getattr(a, "cwd", None), learn=False)
        if found:
            return found["issue"]["ref"], session
        return f"session-{session}", session
    raise StopsError("pass --work-item, --issue, or --session (or --list)", "usage")


def checkpoint_cmd(sr: Path, a, *, db=None) -> dict:
    """Write, show, list, or resolve a structured stop checkpoint."""
    if getattr(a, "list", False):
        cps = store.list_checkpoints(sr, include_resolved=bool(getattr(a, "all", False)))
        return {"checkpoints": cps, "count": len(cps)}
    ref, session = _resolve_checkpoint_ref(sr, a, db=db)
    if getattr(a, "show", False):
        cp = store.read_checkpoint(sr, ref)
        if cp is None:
            raise StopsError(f"no checkpoint for {ref}", "invalid")
        return {"ref": ref, "path": str(store.checkpoint_path(sr, ref)), "checkpoint": cp}


# -- on-demand failure diagnosis & resume prompt ----------------------------------------------------


def _resolve_target_ref(sr: Path, raw_ref: str, *, db=None) -> str:
    target = raw_ref.strip()
    issues = store.load_issues(sr)
    if target in issues:
        return target
    for ref, row in issues.items():
        if target in store.work_item_refs(row):
            return ref
    if db is not None:
        try:
            return label(db.get(target))
        except Exception:  # noqa: BLE001
            pass
    return target


def diagnose_cmd(sr: Path, a, *, db=None) -> dict:
    """List/inspect failure-triage records or queue diagnosis for a stalled/failed ref."""
    raw_ref = (getattr(a, "ref", None) or "").strip() or None
    include_all = bool(getattr(a, "all", False))
    list_mode = bool(getattr(a, "list", False)) or bool(getattr(a, "status", False)) or raw_ref is None
    if list_mode:
        resolved = _resolve_target_ref(sr, raw_ref, db=db) if raw_ref else None
        records = failure_triage.list_failures(sr, work_item=resolved, include_resolved=include_all)
        if raw_ref and not records:
            direct = failure_triage.load_failure(sr, raw_ref, fail_open=True)
            if direct is not None:
                records = [direct]
        return {
            "failures": records,
            "count": len(records),
            "by_state": dict(sorted(Counter(r["state"] for r in records).items())),
        }

    resolved = _resolve_target_ref(sr, raw_ref, db=db)
    rec = failure_triage.load_failure(sr, raw_ref, fail_open=True)
    if rec is None:
        all_f = failure_triage.list_failures(sr, include_resolved=False)
        for cand in all_f:
            if (cand.get("work_item") in (raw_ref, resolved)
                    or cand.get("checkpoint_ref") in (raw_ref, resolved)
                    or cand.get("run_id") == raw_ref):
                rec = cand
                break
    if rec is None:
        cp = store.read_checkpoint(sr, resolved, fail_open=True) or store.read_checkpoint(sr, raw_ref, fail_open=True)
        if cp is not None:
            cp_ref = cp["ref"]
            rec = failure_triage.upsert_failure(
                sr,
                source="stop_stall",
                primary_id=cp_ref,
                episode=str(cp.get("progress_fingerprint") or cp.get("updated_at") or "manual"),
                code=str(cp.get("stall_reason") or "manual_diagnose"),
                work_item=cp_ref,
                checkpoint_ref=cp_ref,
                error_code=cp.get("stall_reason") or "manual_diagnose",
                error_detail=cp.get("summary") or "On-demand diagnosis requested.",
                failure_trace=list(cp.get("failure_trace") or []),
            )
    if rec is None:
        db_path = default_db_path(sr)
        if db_path.is_file():
            try:
                rstore = RunStore(db_path, read_only=True)
                run_row = rstore.get_run(raw_ref)
                if run_row is None:
                    for st in ("failed", "manual", "interrupted"):
                        matches = [
                            r for r in rstore.list_runs(status=st, limit=500)
                            if r.get("work_item_ref") in (raw_ref, resolved)
                        ]
                        if matches:
                            run_row = matches[0]
                            break
                if run_row is not None and run_row.get("status") in ("failed", "manual", "interrupted"):
                    ap = ((run_row.get("start_args") or {}).get("autopilot") or {})
                    src = "run_failed" if run_row["status"] == "failed" else "run_manual"
                    rec = failure_triage.upsert_failure(
                        sr,
                        source=src,
                        primary_id=run_row["run_id"],
                        episode=str(ap.get("nonce") or run_row.get("attempts") or "0"),
                        code=str(run_row.get("error_code") or run_row["status"]),
                        work_item=run_row.get("work_item_ref") or resolved,
                        run_id=run_row["run_id"],
                        error_code=run_row.get("error_code") or run_row["status"],
                        error_detail=run_row.get("error_detail") or run_row.get("error_code"),
                        failure_trace=[f"on-demand diagnose for {run_row['run_id']} ({run_row['status']})"],
                    )
            except Exception:  # noqa: BLE001
                pass
    if rec is None:
        raise StopsError(f"no stalled checkpoint, failure record, or failed run found for {raw_ref}", "invalid")

    if rec.get("state") in ("resolved", "escalated_hitl"):
        rec = failure_triage.update_failure(
            sr, rec["failure_key"], state="pending", wait_ticks=0,
            append_trace=["on-demand stops diagnose requested"],
        )
    wake.drop(sr, f"diagnose-{rec['failure_key']}")
    return {"queued": True, "failure": rec}


def resume_prompt_cmd(sr: Path, a, *, db=None) -> dict:
    """Print a deterministic, G1-redacted resume prompt built from checkpoint + diagnosis."""
    raw_ref = (getattr(a, "ref", None) or "").strip()
    if not raw_ref:
        raise StopsError("a ref is required for resume-prompt", "usage")
    resolved = _resolve_target_ref(sr, raw_ref, db=db)
    cp = (store.read_checkpoint(sr, resolved, fail_open=True)
          or store.read_checkpoint(sr, raw_ref, fail_open=True)
          or store.find_open_checkpoint(sr, ref=resolved))
    failures = failure_triage.list_failures(sr, work_item=resolved, include_resolved=True)
    if not failures and raw_ref != resolved:
        failures = failure_triage.list_failures(sr, work_item=raw_ref, include_resolved=True)
    if not failures:
        direct = failure_triage.load_failure(sr, raw_ref, fail_open=True)
        if direct is not None:
            failures = [direct]
    latest_failure = failures[0] if failures else None
    if cp is None and latest_failure is None:
        raise StopsError(f"no checkpoint or failure record for {raw_ref}", "invalid")

    ref_label = (cp or {}).get("ref") or (latest_failure or {}).get("work_item") or resolved
    state = (cp or {}).get("state") or (latest_failure or {}).get("state") or "unknown"
    diag = (cp or {}).get("diagnosis") or (latest_failure or {}).get("diagnosis")
    issues = store.load_issues(sr)
    issue = issues.get(ref_label) or issues.get(resolved)
    unmet = store.unmet(issue) if issue else []

    lines = [f"Resume work on {ref_label} (state: {state})."]
    if cp and cp.get("summary"):
        lines.append(f"Summary: {cp['summary']}")
    elif latest_failure and latest_failure.get("error_detail"):
        lines.append(f"Failure detail: {latest_failure['error_detail']}")
    if isinstance(diag, dict):
        if diag.get("root_cause"):
            lines.append(f"Diagnosis root cause: {diag['root_cause']}")
        pa = diag.get("plan_adjustment")
        if isinstance(pa, dict):
            if pa.get("new_approach"):
                lines.append(f"Plan adjustment: {pa['new_approach']}")
            if pa.get("revised_steps"):
                lines.append("Revised steps:")
                lines.extend(f"- {s}" for s in pa["revised_steps"])
            if pa.get("avoid"):
                lines.append("Avoid repeating:")
                lines.extend(f"- {s}" for s in pa["avoid"])
    if cp and cp.get("remaining"):
        lines.append("Remaining items:")
        for rem in cp["remaining"]:
            if isinstance(rem, dict):
                lines.append(f"- {rem.get('id', '?')}: {rem.get('action', '')}")
    if unmet:
        lines.append("Unmet acceptance criteria:")
        lines.extend(f"- {c['id']}: {c['text']}" for c in unmet)
    if cp and cp.get("next_command_or_prompt"):
        lines.append(f"Next step: {cp['next_command_or_prompt']}")

    prompt = hitl.redact("\n".join(lines), limit=hitl.MAX_BODY)
    return {"ref": ref_label, "state": state, "prompt": prompt}
    if getattr(a, "resolve", False):
        cp = store.resolve_checkpoint(sr, ref)
        if cp is None:
            raise StopsError(f"no checkpoint for {ref}", "invalid")
        return {"resolved": True, "ref": ref, "path": str(store.checkpoint_path(sr, ref)), "checkpoint": cp}
    summary = (getattr(a, "summary", None) or "").strip()
    if not summary:
        raise StopsError("--summary is required to write a checkpoint", "usage")
    cwd = getattr(a, "cwd", None) or os.getcwd()
    cp = store.write_checkpoint(
        sr,
        ref,
        session=session,
        state="active",
        incomplete=False,
        needs_replan=False,
        summary=summary,
        done_so_far=getattr(a, "done", None) or (),
        remaining=getattr(a, "remaining", None) or (),
        follow_ups=getattr(a, "follow_up", None) or (),
        next_command_or_prompt=getattr(a, "next_step", None) or "",
        cwd=cwd,
    )
    return {"ref": ref, "path": str(store.checkpoint_path(sr, ref)), "checkpoint": cp}


# -- on-demand failure diagnosis & resume prompt ----------------------------------------------------


def _resolve_target_ref(sr: Path, raw_ref: str, *, db=None) -> str:
    target = raw_ref.strip()
    issues = store.load_issues(sr)
    if target in issues:
        return target
    for ref, row in issues.items():
        if target in store.work_item_refs(row):
            return ref
    if db is not None:
        try:
            return label(db.get(target))
        except Exception:  # noqa: BLE001
            pass
    return target


def diagnose_cmd(sr: Path, a, *, db=None) -> dict:
    """List/inspect failure-triage records or queue diagnosis for a stalled/failed ref."""
    raw_ref = (getattr(a, "ref", None) or "").strip() or None
    include_all = bool(getattr(a, "all", False))
    list_mode = bool(getattr(a, "list", False)) or bool(getattr(a, "status", False)) or raw_ref is None
    if list_mode:
        resolved = _resolve_target_ref(sr, raw_ref, db=db) if raw_ref else None
        records = failure_triage.list_failures(sr, work_item=resolved, include_resolved=include_all)
        if raw_ref and not records:
            direct = failure_triage.load_failure(sr, raw_ref, fail_open=True)
            if direct is not None:
                records = [direct]
        return {
            "failures": records,
            "count": len(records),
            "by_state": dict(sorted(Counter(r["state"] for r in records).items())),
        }

    resolved = _resolve_target_ref(sr, raw_ref, db=db)
    rec = failure_triage.load_failure(sr, raw_ref, fail_open=True)
    if rec is None:
        all_f = failure_triage.list_failures(sr, include_resolved=False)
        for cand in all_f:
            if (cand.get("work_item") in (raw_ref, resolved)
                    or cand.get("checkpoint_ref") in (raw_ref, resolved)
                    or cand.get("run_id") == raw_ref):
                rec = cand
                break
    if rec is None:
        cp = store.read_checkpoint(sr, resolved, fail_open=True) or store.read_checkpoint(sr, raw_ref, fail_open=True)
        if cp is not None:
            cp_ref = cp["ref"]
            rec = failure_triage.upsert_failure(
                sr,
                source="stop_stall",
                primary_id=cp_ref,
                episode=str(cp.get("progress_fingerprint") or cp.get("updated_at") or "manual"),
                code=str(cp.get("stall_reason") or "manual_diagnose"),
                work_item=cp_ref,
                checkpoint_ref=cp_ref,
                error_code=cp.get("stall_reason") or "manual_diagnose",
                error_detail=cp.get("summary") or "On-demand diagnosis requested.",
                failure_trace=list(cp.get("failure_trace") or []),
            )
    if rec is None:
        db_path = default_db_path(sr)
        if db_path.is_file():
            try:
                rstore = RunStore(db_path, read_only=True)
                run_row = rstore.get_run(raw_ref)
                if run_row is None:
                    for st in ("failed", "manual", "interrupted"):
                        matches = [
                            r for r in rstore.list_runs(status=st, limit=500)
                            if r.get("work_item_ref") in (raw_ref, resolved)
                        ]
                        if matches:
                            run_row = matches[0]
                            break
                if run_row is not None and run_row.get("status") in ("failed", "manual", "interrupted"):
                    ap = ((run_row.get("start_args") or {}).get("autopilot") or {})
                    src = "run_failed" if run_row["status"] == "failed" else "run_manual"
                    rec = failure_triage.upsert_failure(
                        sr,
                        source=src,
                        primary_id=run_row["run_id"],
                        episode=str(ap.get("nonce") or run_row.get("attempts") or "0"),
                        code=str(run_row.get("error_code") or run_row["status"]),
                        work_item=run_row.get("work_item_ref") or resolved,
                        run_id=run_row["run_id"],
                        error_code=run_row.get("error_code") or run_row["status"],
                        error_detail=run_row.get("error_detail") or run_row.get("error_code"),
                        failure_trace=[f"on-demand diagnose for {run_row['run_id']} ({run_row['status']})"],
                    )
            except Exception:  # noqa: BLE001
                pass
    if rec is None:
        raise StopsError(f"no stalled checkpoint, failure record, or failed run found for {raw_ref}", "invalid")

    if rec.get("state") in ("resolved", "escalated_hitl"):
        rec = failure_triage.update_failure(
            sr, rec["failure_key"], state="pending", wait_ticks=0,
            append_trace=["on-demand stops diagnose requested"],
        )
    wake.drop(sr, f"diagnose-{rec['failure_key']}")
    return {"queued": True, "failure": rec}


def resume_prompt_cmd(sr: Path, a, *, db=None) -> dict:
    """Print a deterministic, G1-redacted resume prompt built from checkpoint + diagnosis."""
    raw_ref = (getattr(a, "ref", None) or "").strip()
    if not raw_ref:
        raise StopsError("a ref is required for resume-prompt", "usage")
    resolved = _resolve_target_ref(sr, raw_ref, db=db)
    cp = (store.read_checkpoint(sr, resolved, fail_open=True)
          or store.read_checkpoint(sr, raw_ref, fail_open=True)
          or store.find_open_checkpoint(sr, ref=resolved))
    failures = failure_triage.list_failures(sr, work_item=resolved, include_resolved=True)
    if not failures and raw_ref != resolved:
        failures = failure_triage.list_failures(sr, work_item=raw_ref, include_resolved=True)
    if not failures:
        direct = failure_triage.load_failure(sr, raw_ref, fail_open=True)
        if direct is not None:
            failures = [direct]
    latest_failure = failures[0] if failures else None
    if cp is None and latest_failure is None:
        raise StopsError(f"no checkpoint or failure record for {raw_ref}", "invalid")

    ref_label = (cp or {}).get("ref") or (latest_failure or {}).get("work_item") or resolved
    state = (cp or {}).get("state") or (latest_failure or {}).get("state") or "unknown"
    diag = (cp or {}).get("diagnosis") or (latest_failure or {}).get("diagnosis")
    issues = store.load_issues(sr)
    issue = issues.get(ref_label) or issues.get(resolved)
    unmet = store.unmet(issue) if issue else []

    lines = [f"Resume work on {ref_label} (state: {state})."]
    if cp and cp.get("summary"):
        lines.append(f"Summary: {cp['summary']}")
    elif latest_failure and latest_failure.get("error_detail"):
        lines.append(f"Failure detail: {latest_failure['error_detail']}")
    if isinstance(diag, dict):
        if diag.get("root_cause"):
            lines.append(f"Diagnosis root cause: {diag['root_cause']}")
        pa = diag.get("plan_adjustment")
        if isinstance(pa, dict):
            if pa.get("new_approach"):
                lines.append(f"Plan adjustment: {pa['new_approach']}")
            if pa.get("revised_steps"):
                lines.append("Revised steps:")
                lines.extend(f"- {s}" for s in pa["revised_steps"])
            if pa.get("avoid"):
                lines.append("Avoid repeating:")
                lines.extend(f"- {s}" for s in pa["avoid"])
    if cp and cp.get("remaining"):
        lines.append("Remaining items:")
        for rem in cp["remaining"]:
            if isinstance(rem, dict):
                lines.append(f"- {rem.get('id', '?')}: {rem.get('action', '')}")
    if unmet:
        lines.append("Unmet acceptance criteria:")
        lines.extend(f"- {c['id']}: {c['text']}" for c in unmet)
    if cp and cp.get("next_command_or_prompt"):
        lines.append(f"Next step: {cp['next_command_or_prompt']}")

    prompt = hitl.redact("\n".join(lines), limit=hitl.MAX_BODY)
    return {"ref": ref_label, "state": state, "prompt": prompt}
