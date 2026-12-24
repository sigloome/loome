#!/usr/bin/env python3
"""Stop-judgement hooks (docs/design/stop-control.md): classify why a turn stops or asks.

Modes (argv[1]):
  stop  - stop hook: the turn is ending. Judges the reply's closing question, or a stop with
          no question against the bound issue (done / open HITL item / idle).
  ask   - pre_tool_use hook on the host's ask, next-step and cross-session send tools. The
          tool is recognised by the shape of its input, not by its name.
  bind  - session_start hook: bind the session to its issue from records (the run store, the
          issue index `stops index` writes), else to the issue of the session it was started
          from; judges nothing. `stop` and `ask` do the same for a session that is still
          unbound, at most once every few minutes. A session nothing can place gets one line of
          context saying how its agent declares the issue (`stops bind <issue>`).
  prompt - user_prompt_submit hook: look for an issue key on the first prompt. Give the
          agent its own session ID and the registration rules on user turns. The scheduled
          watchdog's prompt is blocked first when no bound session could be resumed. Also
          emits a concise checkpoint recovery pointer once per turn when needed.
  edit   - post_tool_use hook (Write/Edit/MultiEdit): when optional `persistent.enabled` is
          true in stop-control.json, records edited file paths per session for unbound-edit
          detection (ignoring temporary scratchpad paths).

Every stop becomes one line in `<state-root>/stops/records.jsonl` (private, no message text)
with the class and what enforce mode would do. Each avoidable cause has a mode in
`<state-root>/config/stop-control.json`: `observe` (default) only records; `enforce` bounces
once per turn by default, or up to `max_reminders` when optional `persistent.enabled` is true
(Stop: `decision: block`; PreToolUse: `permissionDecision: deny`).
A hard gate, an unbound read-only session and anything the rules cannot classify always pass.

No network, no model call, standard library only (one local `git rev-parse` through
`session_rules`, to leave a repo install's sessions to that install's own hook; the watchdog
pre-check also reads the local record store when the issue index is stale). Fails open: malformed input, a missing
store or any exception exits 0 with no output.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CORE = HERE.parent
INSTALL_ROOT = CORE.parent


def _state_root() -> Path:
    env = os.environ.get("LOOME_STATE_ROOT")
    if env and Path(env).expanduser().is_absolute():
        return Path(env).expanduser()
    sys.path.insert(0, str(CORE / "decisions"))
    import ledger as ledger_mod  # noqa: PLC0415 - the one shared state-root resolver for hooks
    return ledger_mod.resolve_state_root(INSTALL_ROOT)


def _stops():
    if str(INSTALL_ROOT) not in sys.path:
        sys.path.insert(0, str(INSTALL_ROOT))
    from core.workflow import stops  # noqa: PLC0415
    return stops


def _str(payload: dict, *keys: str) -> str:
    for k in keys:
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            return v
    return ""


def event_of(mode: str, payload: dict) -> dict | None:
    """The neutral stop event of a hook payload, or None when the payload is not one."""
    if mode == "stop":
        return {"channel": "stop", "text": _str(payload, "last_assistant_message", "assistant_message", "response"),
                "stop_hook_active": bool(payload.get("stop_hook_active"))}
    if mode != "ask":
        return None
    ti = payload.get("tool_input")
    if not isinstance(ti, dict):
        return None
    if isinstance(ti.get("questions"), list):  # structured question tool
        texts, options = [], []
        for q in ti["questions"]:
            if not isinstance(q, dict):
                continue
            texts.append(str(q.get("question") or ""))
            labels = []
            for o in q.get("options") or []:
                if isinstance(o, dict):
                    labels.append(str(o.get("label") or ""))
                    texts += [labels[-1], str(o.get("description") or "")]
            options.append(labels)
        return {"channel": "ask", "text": "\n".join(texts), "questions": options}
    if "recap" in ti or "ask" in ti or "actions" in ti:  # next-step box
        actions = [a for a in ti.get("actions") or [] if isinstance(a, dict)] if isinstance(ti.get("actions"), list) else []
        return {"channel": "wrap_up", "text": ti.get("ask") if isinstance(ti.get("ask"), str) else "", "actions": actions}
    if isinstance(ti.get("message"), str):  # message to another session
        return {"channel": "relay", "text": ti["message"]}
    return None


def load_shapes(adapters_root: Path | None = None) -> dict:
    """The host protocol of asks (`adapters/<host>/stops/shapes.json`), merged over the installed
    adapters; {} when none is readable (then nothing host-shaped is called avoidable)."""
    out: dict = {}
    root = adapters_root or Path(os.environ.get("LOOME_ADAPTERS_ROOT") or INSTALL_ROOT / "adapters")
    for path in sorted(root.glob("*/stops/shapes.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            out.update(data)
    return out


def _listed_id() -> str | None:
    """The id the host's session list uses for this session, from the environment variable the
    adapter names (`session_list_id_env` in `stops/shapes.json`)."""
    name = load_shapes().get("session_list_id_env")
    return (os.environ.get(name) or None) if isinstance(name, str) and name else None


def _lineage(listed: str | None, adapters_root: Path | None = None) -> list[dict]:
    """The sessions this one was started from, nearest first, as the installed adapters'
    `stops/sessions.py` ports report them ({listed, session}); [] when none knows."""
    if not listed:
        return []
    import importlib.util  # noqa: PLC0415
    root = adapters_root or Path(os.environ.get("LOOME_ADAPTERS_ROOT") or INSTALL_ROOT / "adapters")
    for path in sorted(root.glob("*/stops/sessions.py")):
        try:
            spec = importlib.util.spec_from_file_location(f"loome_stops_sessions_{path.parent.parent.name.replace('-', '_')}", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            chain = mod.lineage(listed, os.environ)
        except Exception:  # noqa: BLE001 - a port that fails knows no family
            continue
        if chain:
            return [c for c in chain if isinstance(c, dict)]
    return []


def _inherit(stops, sr: Path, session: str, listed: str | None) -> dict | None:
    """The issue of the nearest bound session this one was started from, bound to this session."""
    for parent in _lineage(listed):
        found = stops.lookup(sr, parent.get("session"), None, learn=False, listed=parent.get("listed"))
        by_run = found and (found["via"] == "run_store"
                            or str((found.get("binding") or {}).get("auto") or "").startswith("run_"))
        if found and not by_run:  # a run's sessions are the tick's; nothing is inherited from them
            return stops.bind_as(sr, session, found["issue"]["ref"], "inherited", desktop_session=listed)
    return None


def _record_bind(stops, sr: Path, session: str, payload: dict, res: dict) -> None:
    kind = res.get("via") if res.get("via") in ("inherited", "prompt_key") else "auto"
    stops.append_record(sr, {
        "ts": stops.now_iso(), "host": _str(payload, "host") or os.environ.get("LOOME_HOST") or "unknown",
        "session": session, "issue": res.get("ref"), "channel": "bind",
        "class": f"bind:{kind}" if res["bound"] else "bind:unbound", "rule": res.get("via") or res.get("reason"),
        "no_criteria": bool(res.get("no_criteria"))})


def auto_bind(stops, sr: Path, session: str, cwd: str, payload: dict, *, force: bool = False) -> dict | None:
    """Place a session nobody bound and record the outcome: from records of its own directory and
    branch (`stops.auto_bind`), else from the session it was started from. A miss is remembered
    for a while, so the Stop path does not repeat the search every turn."""
    if session == "unknown" or (not force and stops.auto_tried(sr, session)):
        return None
    listed = _listed_id()
    res = stops.auto_bind(sr, session, cwd, desktop_session=listed)
    if not res["bound"]:
        res = _inherit(stops, sr, session, listed) or res
    if not res["bound"]:
        stops.mark_auto_tried(sr, session)
    _record_bind(stops, sr, session, payload, res)
    return res


def _bound(stops, sr: Path, session: str, cwd: str, payload: dict, *, force: bool = False) -> dict | None:
    """The session's binding. An automatic binding made on another branch is dropped first, and a
    session without a binding is placed from records; a failure there leaves it unbound."""
    listed = _listed_id()
    found = stops.lookup(sr, session, cwd, listed=listed)
    try:
        if found and stops.stale_auto(found, cwd):
            stale, found = found, None  # never judged on the old issue, even if the cleanup below fails
            stops.drop_auto(sr, stale["issue"]["ref"], session=session, cwd=stale["binding"].get("cwd"))
            found = stops.lookup(sr, session, cwd, listed=listed)
        if not found and (auto_bind(stops, sr, session, cwd, payload, force=force) or {}).get("bound"):
            found = stops.lookup(sr, session, cwd, listed=listed)
    except Exception:  # noqa: BLE001 - binding is best effort; the stop is still judged and recorded
        pass
    return found


# One line of context for a session nothing could place: how its agent names the issue itself.
DECLARE_HINT = ("Stop control: this session is not bound to an issue. For development and testing use "
                "following-development-process and stops track. To identify an existing issue without owning "
                "work use `python3 -B {cli} stops bind <issue>`. Skip this if the request belongs to no issue.")


def _cli() -> str:
    path = CORE / "delivery-workflow" / "delivery.py"
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


def _work_context(stops, sr, session, payload, *, start_git_state=None):
    """Classifying a request belongs to the agent. Only a validated opaque ID enters this prompt."""
    event = payload.get("hook_event_name")
    if not event or not stops.safe_session(session) or not _str(payload, "prompt", "user_prompt"):
        return None
    # A transient scheduler failure must not let Stop reuse the previous prompt's authority.
    if not stops.begin_prompt(sr, session, _turn_id(stops, payload), start_git_state=start_git_state):
        return None
    held = stops.lookup(sr, session, learn=False)
    if stops.managed_run(sr, session, held):
        return None
    hint = (f"SF-1 (must, development and testing only): before work, read following-development-process "
            f"and run `python3 -B {_cli()} stops track --session {session} "
            "--work-item REF` on each work turn. If new, replace --work-item REF with --title TITLE "
            "[--parent WORK_ITEM] --criterion CHECK. Reuse the same task on resume. "
            "SF-2: own regression through repair, retest and review. Interactive owners dispatch long work and test fixes, record delegated or pending_dispatch and return without waiting. "
            "Use --role worker for delegated tests on an owner's issue, --role report only when the user "
            "limits the whole task to a report. Respect explicit limits, pauses and hard gates. "
            "SF-3 (must, owner and worker): for each confirmed failure including one handed to you, before "
            f"editing code or returning results, run `stops progress REF --session {session} "
            "--stage failed --case ID --evidence PROOF` via the same CLI. A worker then returns evidence. "
            "The owner records fixed and passed separately for that ID, then done with verified --met ACn. "
            "Do not register ordinary questions or status checks.")
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": hint}}


def _precheck_marked(prompt: str) -> bool:
    """Whether the prompt starts with the prefix an adapter names for its scheduled watchdog
    (`precheck_prompt_prefix` in `stops/watchdog.json`)."""
    root = Path(os.environ.get("LOOME_ADAPTERS_ROOT") or INSTALL_ROOT / "adapters")
    for path in root.glob("*/stops/watchdog.json"):
        try:
            prefix = json.loads(path.read_text(encoding="utf-8")).get("precheck_prompt_prefix")
        except Exception:  # noqa: BLE001 - an unreadable adapter file marks nothing
            continue
        if isinstance(prefix, str) and prefix and prompt.startswith(prefix):
            return True
    return False


def _precheck(sr: Path, payload: dict) -> dict | None:
    """A block when the scheduled watchdog has nothing it could resume, so no model call is made.
    Anything uncertain, an error included, lets the prompt through."""
    if not _precheck_marked(_str(payload, "prompt", "user_prompt")):
        return None
    try:
        sys.path.insert(0, str(CORE / "delivery-workflow"))
        import stops as commands  # noqa: PLC0415 - only for the watchdog's own prompt
        res = commands.precheck(sr)
    except Exception:  # noqa: BLE001 - a missed resume is worse than an unneeded run
        return None
    if not res["blocked"]:
        return None
    reason = "loome watchdog pre-check: no bound session can be resumed, so no model run was started."
    if res["resume_cap"]:
        reason += " Stopped at the resume cap and waiting for you: " + ", ".join(res["resume_cap"]) + "."
    return {"decision": "block", "reason": reason}


def _turn_id(stops, payload):
    """Only native identifiers can match a prompt with its Stop."""
    key = _str(payload, "turn_id")
    return key if not payload.get("synthetic_turn_id") and stops.safe_session(key) else None


def _first_prompt(stops, sr: Path, session: str, cwd: str, payload: dict) -> None:
    """A still-unbound session's first prompt: bind to the one open issue whose key it contains.
    Only the first prompt is looked at; nothing of its text is stored."""
    if session == "unknown" or stops.prompted(sr, session):
        return None
    try:
        stops.mark_prompted(sr, session)
        if stops.lookup(sr, session, cwd, listed=_listed_id()):
            return None
        hit = stops.prompt_key(sr, _str(payload, "prompt", "user_prompt"))
        if hit.get("ref"):
            _record_bind(stops, sr, session, payload,
                         stops.bind_as(sr, session, hit["ref"], "prompt_key", desktop_session=_listed_id()))
    except Exception:  # noqa: BLE001 - binding is best effort
        pass
    return None


def _inspect_git(cwd: str) -> dict | None:
    if str(INSTALL_ROOT) not in sys.path:
        sys.path.insert(0, str(INSTALL_ROOT))
    from core.workflow import worktree_state  # noqa: PLC0415
    return worktree_state.inspect_worktree_state(cwd)


def _edited_path(payload: dict) -> str:
    ti = payload.get("tool_input")
    if not isinstance(ti, dict):
        return ""
    for key in ("file_path", "notebook_path", "path"):
        val = ti.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _host_name(payload: dict) -> str:
    return _str(payload, "host") or os.environ.get("LOOME_HOST") or "unknown"


def _is_temp_edit_path(path_str: str, cwd: str, sr: Path) -> bool:
    """True when `path_str` targets a temporary scratchpad directory (excluded from unbound edit gating)."""
    try:
        raw = Path(path_str).expanduser()
        target = (raw if raw.is_absolute() else Path(cwd) / raw).resolve()
    except OSError:
        return False
    loome_temps = [Path(sr) / "tmp"]
    if cwd:
        loome_temps.append(Path(cwd) / "local" / "tmp")
    for root in loome_temps:
        try:
            r = root.resolve()
        except OSError:
            continue
        if target == r or target.is_relative_to(r):
            return True
    os_temps = [Path("/tmp"), Path("/private/tmp"), Path("/var/folders")]
    tmpdir = os.environ.get("TMPDIR")
    if tmpdir and tmpdir.strip():
        os_temps.append(Path(tmpdir).expanduser())
    os_resolved = []
    for root in os_temps:
        try:
            os_resolved.append(root.resolve())
        except OSError:
            continue
    if cwd:
        try:
            cwd_res = Path(cwd).resolve()
            if cwd_res not in os_resolved and (target == cwd_res or target.is_relative_to(cwd_res)):
                return False
        except OSError:
            pass
    return any(target == r or target.is_relative_to(r) for r in os_resolved)


def handle(mode: str, payload: dict, *, state_root: Path | None = None) -> dict | None:
    """Judge one hook payload. Returns the hook output to print (a bounce) or None (pass)."""
    if not isinstance(payload, dict):
        return None
    if payload.get("agent_id"):
        return None
    if payload.get("stop_ineligible") and not (mode == "stop" and payload.get("host_limit_hit")):
        return None
    if mode == "stop" and (payload.get("hook_event_name") not in (None, "Stop")
                           or payload.get("background_tasks") or payload.get("session_crons")):
        return None
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else os.getcwd()
    if mode == "edit":
        if state_root is None:
            import session_rules  # noqa: PLC0415
            if session_rules.repo_install_elsewhere(cwd, CORE):
                return None
        stops = _stops()
        sr = Path(state_root) if state_root is not None else _state_root()
        if not stops.load_persistent_config(sr).get("enabled"):
            return None
        session = _str(payload, "session_id", "sessionId") or "unknown"
        path = _edited_path(payload)
        if path and not _is_temp_edit_path(path, cwd, sr) and stops.safe_session(session):
            stops.record_turn_edit(sr, session, path)
        return None
    if mode in ("bind", "prompt"):  # session start or a prompt: bind the session to its issue, judge nothing
        if state_root is None:
            import session_rules  # noqa: PLC0415
            if session_rules.repo_install_elsewhere(cwd, CORE):
                return None
        stops = _stops()
        sr = Path(state_root) if state_root is not None else _state_root()
        session = _str(payload, "session_id", "sessionId") or "unknown"
        if mode == "prompt":
            blocked = _precheck(sr, payload)  # before any turn state: a blocked run leaves none
            if blocked:
                return blocked
            pcfg = stops.load_persistent_config(sr)
            start_git = None
            if pcfg.get("enabled") and stops.safe_session(session) and stops.git_place(cwd).get("linked"):
                start_git = _inspect_git(cwd)
            context = _work_context(stops, sr, session, payload, start_git_state=start_git)
            if context or not payload.get("hook_event_name"):
                _first_prompt(stops, sr, session, cwd, payload)
            if context is not None and stops.safe_session(session):
                found = stops.lookup(sr, session, cwd, learn=False, listed=_listed_id())
                cp = stops.find_open_checkpoint(
                    sr, ref=found["issue"]["ref"] if found else None, session=session, cwd=cwd
                )
                if cp and not stops.checkpoint_banner_shown(sr, session):
                    stops.mark_checkpoint_banner_shown(sr, session)
                    banner = stops.format_checkpoint_banner(sr, cp, one_line=True)
                    hso = context["hookSpecificOutput"]
                    hso["additionalContext"] = banner + "\n" + hso["additionalContext"]
            return context
        found = _bound(stops, sr, session, cwd, payload, force=True)
        managed = stops.managed_run(sr, session, found)
        event = payload.get("hook_event_name")
        hook_event = event if isinstance(event, str) and event else "SessionStart"
        if not managed:
            cp = stops.find_open_checkpoint(
                sr, ref=found["issue"]["ref"] if found else None, session=session, cwd=cwd
            )
            if cp is not None:
                stops.mark_checkpoint_banner_shown(sr, session, from_session_start=True)
                return {"hookSpecificOutput": {
                    "hookEventName": hook_event,
                    "additionalContext": stops.format_checkpoint_banner(sr, cp, one_line=False),
                }}
        if found or managed:
            return None
        if payload.get("source") not in (None, "startup"):
            return None  # the line is said once, at the start; not again after a resume or a compaction
        return {"hookSpecificOutput": {"hookEventName": hook_event,
                                       "additionalContext": DECLARE_HINT.format(cli=_cli())}}
    event = event_of(mode, payload)
    if event is None:
        return None
    if state_root is None:
        import session_rules  # noqa: PLC0415
        if session_rules.repo_install_elsewhere(cwd, CORE):  # the repo install's own hook judges this session
            return None
    stops = _stops()
    sr = Path(state_root) if state_root is not None else _state_root()
    session = _str(payload, "session_id", "sessionId") or "unknown"
    try:
        found = _bound(stops, sr, session, cwd, payload)
    except stops.StopsError:
        found = None  # Unknown ownership never authorizes a continuation.
    issue = found["issue"] if found else None
    binding = found.get("binding") if found else None
    if binding and not binding.get("desktop_session"):
        listed = _listed_id()
        if listed:
            stops.note_listed_id(sr, issue["ref"], session, listed)
    is_stop = event["channel"] == "stop"
    items = stops.open_items_for(sr, issue) if issue and is_stop else []
    asked = stops.asked_this_turn(sr, session) if is_stop else None
    verdict = stops.classify(event, issue=issue, open_items=items, shapes=load_shapes(), asked=asked)
    if verdict is None:
        return None
    cls = verdict["class"]
    if issue and cls.startswith("avoidable:") and stops.awaiting_work(sr, session):
        cls = "uncertain:other_turn"
        verdict["rule"] = "work_not_renewed"
    elif issue and cls == "avoidable:idle" and stops.handed_off(sr, session):
        cls = "uncertain:handed_off"
        verdict["rule"] = "handed_off"

    pcfg = stops.load_persistent_config(sr)
    cur_turn = stops.turn_state(sr, session) if (is_stop and stops.safe_session(session)) else None
    git_state = None
    git_inspected = False

    def get_git(target_cwd: str | None = None) -> dict | None:
        nonlocal git_state, git_inspected
        if not git_inspected:
            git_inspected = True
            git_state = _inspect_git(target_cwd or cwd)
        return git_state

    if is_stop:
        if cls == "done" and issue is not None and pcfg.get("enabled"):
            gs = get_git(cwd)
            if gs and gs.get("dirty_files"):
                cp = stops.lookup_checkpoint_for_issue(sr, issue)
                if not stops.checkpoint_is_fresh(cp, gs, turn=cur_turn):
                    cls = "avoidable:idle"
                    verdict["rule"] = "dirty_worktree"
        elif cls == "avoidable:idle" and issue is not None:
            cp = stops.lookup_checkpoint_for_issue(sr, issue)
            if cp and cp.get("state") == "active" and cp.get("incomplete") is False:
                gs = get_git(cwd)
                if stops.checkpoint_is_fresh(cp, gs, turn=cur_turn):
                    cls = "checkpointed"
                    verdict["rule"] = "checkpoint_fresh"
        elif cls == "uncertain:unbound" and verdict["rule"] == "no_binding" and pcfg.get("enabled"):
            if stops.safe_session(session) and stops.turn_has_edits(sr, session, cwd, git_state_fn=get_git):
                cp = stops.read_checkpoint(sr, f"session-{session}", fail_open=True)
                if (cp and cp.get("state") == "active" and cp.get("incomplete") is False
                        and stops.checkpoint_is_fresh(cp, get_git(cwd), turn=cur_turn)):
                    cls = "checkpointed"
                    verdict["rule"] = "checkpoint_fresh"
                else:
                    cls = "avoidable:idle"
                    verdict["rule"] = "unbound_edits"

    if verdict["rule"] == "unbound_edits":
        bound = stops.safe_session(session) and not stops.managed_run(sr, session, None)
    else:
        bound = (bool(found) and stops.safe_session(session) and not stops.managed_run(sr, session, found)
                 and stops.owns_work(issue, binding))

    host_limit_hit = bool(payload.get("host_limit_hit"))
    stop_attempt = payload.get("execution_num") if isinstance(payload.get("execution_num"), int) else None
    fingerprint = None
    if is_stop and pcfg.get("enabled") and bound and (cls.startswith("avoidable:") or host_limit_hit):
        fingerprint = stops.compute_progress_fingerprint(issue, get_git(cwd))

    d = stops.decide(
        sr, cls, session=session, bound=bound, stop_hook_active=bool(event.get("stop_hook_active")),
        asked=verdict["rule"] == "asked_this_turn", issue=issue, fingerprint=fingerprint,
        host_limit_hit=host_limit_hit, stop_attempt=stop_attempt, persistent_cfg=pcfg,
        channel=event["channel"],
    )
    host = _host_name(payload)
    bounce = stops.record_judgement(sr, {
        "ts": stops.now_iso(), "host": host,
        "session": session, "issue": issue["ref"] if issue else None, "bound_via": found["via"] if found else None,
        "channel": event["channel"], "class": cls, "rule": verdict["rule"], "would": d["would"],
        "decision": d["decision"], "mode": d["mode"], "guard": d["guard"]},
        _turn_id(stops, payload), persistent_cfg=pcfg, decision_detail=d,
        issue_ref=issue["ref"] if issue else None)

    if d.get("escalate_now"):
        stall_ref = issue["ref"] if issue is not None else f"session-{session}"
        stops.write_stall_escalation(
            sr,
            stall_ref,
            session=session,
            host=host,
            stall_reason=str(d.get("stall_reason") or "reminder_cap"),
            mode=d.get("mode"),
            git_state=get_git(cwd),
            fingerprint=fingerprint,
            reminder_count=int(d.get("reminder_count") or 0),
            no_progress_streak=int(d.get("no_progress_streak") or 0),
            failure_trace=[f"stop {verdict['rule']}: {cls}"],
        )

    if not bounce:
        if is_stop and not d.get("suppressed"):
            try:
                from core.workflow import prose_auditor  # noqa: PLC0415
                if not os.environ.get(prose_auditor.AUDITOR_ACTIVE_ENV):
                    acfg = prose_auditor.load_auditor_config(sr)
                    if prose_auditor.should_audit(cls, event.get("text") or "", acfg):
                        prose_auditor.enqueue_audit(sr, {
                            "host": host,
                            "session": session,
                            "turn_id": _turn_id(stops, payload),
                            "issue": issue["ref"] if issue else None,
                            "subcause": cls,
                            "rule": verdict["rule"],
                            "cwd": cwd,
                            "reply_text": event.get("text") or "",
                        })
            except Exception:  # noqa: BLE001 - async audit enqueue must never affect stop hook
                pass
        # Native hooks keep their mark until the next prompt, including across replays.
        if is_stop and not payload.get("hook_event_name") and not payload.get("turn_id"):
            stops.end_turn(sr, session)
        return None
    reason = stops.reason_for(
        cls,
        issue,
        rule=verdict["rule"],
        checkpoint_only=bool(d.get("checkpoint_only")),
        reminder_num=d.get("reminder_num"),
        max_reminders=d.get("max_reminders"),
        dirty_files=(git_state or {}).get("dirty_files"),
        session=session,
    )
    if cls == "avoidable:idle" and issue and issue.get("work") and not d.get("checkpoint_only") and verdict["rule"] != "dirty_worktree":
        reason += (" SC-1 (required): inspect stops report --work-item for this task. Reproduce and fix in-scope "
                   "failures, retest each under the same conditions, review, and record stops progress with evidence. "
                   "Do not override a pause, report-only scope or safety boundary.")
    if event["channel"] == "stop":
        return {"decision": "block", "reason": reason}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    mode = argv[0] if argv else ""
    if mode not in ("stop", "ask", "bind", "prompt", "edit"):
        return 0
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        out = handle(mode, payload)
        if out:
            sys.stdout.write(json.dumps(out, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - a judgement hook must never break or block a session by failing
        return 0
    return 0


if __name__ == "__main__":
    try:
        import hook_timing
    except Exception:  # noqa: BLE001 - without the timer the hook still fails open
        sys.exit(main())
    sys.exit(hook_timing.run("stop_judge", main))
