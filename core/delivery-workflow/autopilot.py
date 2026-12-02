"""Autopilot tick and status (docs/design/autopilot-and-hitl-loop.md, sections 3-6 and 8).

Standard library only. The tick is a zero-token command: it holds an exclusive flock for its
whole run, consumes wake files, detects dead runs, applies HITL deadline defaults, turns answers
into resumes, and (after admission) starts queued and new work. It never runs an agent itself:
every start or resume is a detached `delivery.py run ...` process, so the tick does not block.

Core names no host, channel or platform. Anything that touches the data store, the project
repositories or the process launcher comes in as a callable (wired in delivery.py); the run
table, slots, admission and HITL store are the shared core modules.

Run statuses: queued, running, waiting, interrupted, ready, manual. Each tick-owned field of a
row lives under `start_args["autopilot"]`: `crash_attempts` (crash resumes, separate from the
quota attempts of `delivery.scheduling.auto_continue`), `resume` (a queued row that resumes
a session), `item` (an intake item a queued row will start), `processed` (the status whose HITL
items were already opened), `items` (their ids) and `answered` (answer items already consumed).
"""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
if str(LOOME_ROOT) not in sys.path:
    sys.path.insert(0, str(LOOME_ROOT))

from core.handoff import hitl  # noqa: E402
from core.workflow import admission, autopilot_config, liveness, slots, wake  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402

BIG = 100000
STARTING_GRACE_S = 300          # a claimed background row may have no pid for this long
HEARTBEAT_WARN_S = 3600         # a running row untouched for this long only warns
GATE_DEADLINE_H = 24            # a GATE item applies its default "do not" after this
OPEN_STATUSES = ("queued", "running", "waiting", "interrupted", "manual")
RESUME_PREAMBLE = ("Your previous process stopped unexpectedly. Run `git status` to read the worktree "
                   "state, then continue from the step that failed.")
CHAT_START_NOTICE = "Your request was waiting for machine capacity and has started now."
NOTICE = "autopilot_notice"     # `origin.purpose` of items that are information, not a resume answer
TRIGGER_ENV = "LOOME_AUTOPILOT_TRIGGER"

BACKGROUND_PROMPT = """\
Implement this accepted work item up to "branch ready, not pushed".

Item: {ref} ({kind})
Title: {title}
{summary}
Rules for this run:
- Follow the development workflow (skill `development-workflow`): read the requirement, implement in
  this worktree on the branch you are on, run the tests, and commit locally.
- Do not push, merge, deploy, or send anything outside this worktree. A request that needs one of
  those is a decision for the owner: stop and say so in your final report.
- If a permission request is denied, do not look for another route to the same effect.
- Finish with a short report: what changed, which tests ran, what is left.
"""


class AutopilotError(Exception):
    """`code` is "usage" (bad input) or "invalid" (bad state)."""

    def __init__(self, message: str, code: str = "invalid", **extra: Any):
        super().__init__(message)
        self.code = code
        self.extra = extra


# -- paths and small files ------------------------------------------------------------------


def ap_dir(sr: Path) -> Path:
    return Path(sr) / "autopilot"


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _write_private(path: Path, text: str) -> Path:
    _private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)
    return path


def _log(sr: Path, event: str, **fields: Any) -> None:
    try:
        d = _private_dir(ap_dir(sr))
        with open(d / "tick.log", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": _iso(_utcnow()), "event": event, **fields}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _age_s(value: Any, now: dt.datetime) -> float | None:
    try:
        t = dt.datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return (now - t).total_seconds()


def last_tick_path(sr: Path) -> Path:
    return ap_dir(sr) / "last_tick.json"


def _read_last_tick(sr: Path) -> dict | None:
    try:
        data = json.loads(last_tick_path(sr).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# -- row helpers ----------------------------------------------------------------------------


def _sa(row: dict) -> dict:
    sa = row.get("start_args")
    return dict(sa) if isinstance(sa, dict) else {}


def _ap(sa: dict) -> dict:
    ap = sa.get("autopilot")
    sa["autopilot"] = ap if isinstance(ap, dict) else {}
    return sa["autopilot"]


def _rows(store: RunStore, status: str) -> list[dict]:
    return sorted(store.list_runs(status=status, limit=BIG), key=lambda r: (r.get("created_at") or "", r["run_id"]))


def _slot_kind(row: dict) -> str:
    return "chat" if row.get("kind") == "chat" else "background"


def _item_origin(run_id: str, mode: str = "question") -> dict:
    return {"kind": "run", "mode": mode, "run_id": run_id, "purpose": NOTICE}


# -- HITL items opened by the tick -----------------------------------------------------------


class _Items:
    """Opens HITL items and hands them to `hitl.notify` (queued; `hitl.flush` sends them together)."""

    def __init__(self, sr: Path, ctx: dict, now: dt.datetime):
        self.sr, self.ctx, self.now = sr, ctx, now
        self.opened: list[dict] = []

    def open(self, **kw: Any) -> dict:
        item = hitl.open_item(self.sr, now=self.now, **kw)
        try:
            hitl.notify(self.sr, item["id"], **self.ctx)
        except Exception as exc:  # noqa: BLE001 - an outlet problem never stops the tick
            _log(self.sr, "notify_failed", item=item["id"], error=f"{type(exc).__name__}: {exc}")
        self.opened.append({"id": item["id"], "gate": kw.get("gate"), "run_id": (kw.get("origin") or {}).get("run_id")})
        return item

    def h6(self, row: dict, code: str) -> dict:
        ref = row.get("intake_ref") or row["run_id"]
        return self.open(
            hitl_type="permission_admin", title=f"Run {ref} needs a person ({code})",
            body=(f"Run {row['run_id']} is `manual`: {code}. It will not be resumed automatically. "
                  f"Worktree: {row.get('worktree') or '-'}; branch: {row.get('branch') or '-'}."),
            choices=["keep waiting"], recommended="keep waiting", urgency="normal",
            origin=_item_origin(row["run_id"]), gate="H6")

    def h4(self, row: dict) -> dict:
        ref = row.get("intake_ref") or row["run_id"]
        return self.open(
            hitl_type="acceptance_release", title=f"Branch ready for {ref}",
            body=(f"Run {row['run_id']} finished on branch {row.get('branch') or '-'} in "
                  f"{row.get('worktree') or '-'}. Nothing was pushed, merged or deployed."),
            choices=["accept", "rework"], urgency="normal", origin=_item_origin(row["run_id"]), gate="H4")

    def gate(self, row: dict, denials: list[dict]) -> dict:
        lines = [f"- {d.get('tool', '?')} (class {d.get('_class')}, source {d.get('source', '?')})"
                 + (f": {d['target']}" if d.get("target") else "") for d in denials]
        ref = row.get("intake_ref") or row["run_id"]
        deadline = _iso(self.now + dt.timedelta(hours=GATE_DEADLINE_H))
        return self.open(
            hitl_type="permission_admin", title=f"Run {ref}: {len(denials)} request(s) need a decision",
            body="The host denied these requests and the run must not route around them:\n" + "\n".join(lines),
            choices=["do not"], recommended="do not", default="do not", deadline=deadline,
            urgency="normal", origin=_item_origin(row["run_id"]), gate="GATE", hard_gate=True)


def classify_denial(d: dict) -> str:
    """EQ, SKIP or GATE from structural fields only (design section 6).

    The runner adapter may name the class itself; a user "deny" is always GATE; anything else
    is SKIP (impact goes into the final report). A request still denied after its equivalent
    retries (EQ) is raised as a GATE item at the end, never skipped silently.
    """
    cls = d.get("class")
    if cls in ("EQ", "SKIP", "GATE"):
        return cls
    return "GATE" if d.get("source") == "user" else "SKIP"


# -- step helpers ---------------------------------------------------------------------------


def _git_branch(worktree: str | None) -> str | None:
    """Current branch of a worktree, None when it cannot be read (detached HEAD included)."""
    if not worktree or not Path(worktree).is_dir():
        return None
    try:
        proc = subprocess.run(["git", "-C", worktree, "symbolic-ref", "--short", "-q", "HEAD"],
                              capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    out = proc.stdout.strip()
    return out if proc.returncode == 0 and out else None


def _prompt_file(sr: Path, name: str, text: str) -> str:
    return str(_write_private(ap_dir(sr) / "prompts" / f"{name}.md", text))


def _escalate(store: RunStore, items: _Items, row: dict, code: str, out: dict) -> None:
    """interrupted -> manual with an H6 item; marks the row processed so j does not repeat it."""
    sa = _sa(row)
    _ap(sa)["processed"] = "manual"
    if store.transition(row["run_id"], ["interrupted"], "manual", error_code=code, error_detail=code,
                        start_args=sa):
        item = items.h6(row, code)
        sa = _sa(store.get_run(row["run_id"]))
        _ap(sa)["items"] = [*_ap(sa).get("items", []), item["id"]]
        store.set_fields(row["run_id"], start_args=sa)
        out["manual"].append({"run_id": row["run_id"], "code": code})


def _check_liveness(store: RunStore, now: dt.datetime, reader: Any, out: dict) -> None:
    boot = liveness.boot_time(reader)
    for row in _rows(store, "running"):
        reason = None
        rb = row.get("boot_time")
        if rb and boot and rb != boot:
            reason = "boot_changed"
        elif row.get("pid"):
            if not liveness.same_process(row["pid"], row.get("pid_started_at")):
                reason = "pid_gone"
        elif row.get("kind") == "background" and (_age_s(row.get("updated_at"), now) or 0) > STARTING_GRACE_S:
            reason = "no_process"
        if reason:
            if store.transition(row["run_id"], ["running"], "interrupted", error_code="interrupted",
                                error_detail=reason):
                out["interrupted"].append({"run_id": row["run_id"], "reason": reason})
        elif (_age_s(row.get("updated_at"), now) or 0) > HEARTBEAT_WARN_S:
            out["warnings"].append(f"{row['run_id']}: running but untouched for over {HEARTBEAT_WARN_S // 60} min")


def _apply_defaults(sr: Path, ctx: dict, now: dt.datetime, out: dict) -> None:
    for item in hitl.due_defaults(sr, now):
        try:
            hitl.answer(sr, item["id"], item["apply"], by="autopilot:default", **ctx)
            out["defaults_applied"].append({"id": item["id"], "answer": item["apply"]})
        except Exception as exc:  # noqa: BLE001 - e.g. already answered elsewhere; report, go on
            out["warnings"].append(f"default for {item['id']} not applied: {type(exc).__name__}: {exc}")


def _answered_waits(sr: Path, store: RunStore, out: dict) -> None:
    """Answered human waits -> `queued` with the answer as the resume prompt (launched after admission)."""
    for row in _rows(store, "waiting"):
        if row.get("wait_reason") != "human":
            continue
        sa = _sa(row)
        ap = _ap(sa)
        seen = set(ap.get("answered", []))
        answers = [a for a in hitl.answers_for_run(sr, row["run_id"])
                   if (a.get("origin") or {}).get("purpose") != NOTICE and a["id"] not in seen]
        if not answers:
            continue
        text = "\n\n".join((a.get("answer_text") or a.get("answer") or "").strip() for a in answers)
        for a in answers:
            if (a.get("origin") or {}).get("mode") == "deferred_tool":
                # Where a PreToolUse hook can read it. The runner has no deferred-hook support yet,
                # so the run is also resumed with the answer as a plain prompt.
                _write_private(ap_dir(sr) / "answers" / f"{row['run_id']}.json",
                               json.dumps({"item": a["id"], "answer": a.get("answer"),
                                           "text": a.get("answer_text")}))
        ap["answered"] = [*seen, *(a["id"] for a in answers)]
        ap["resume"] = {"prompt_file": _prompt_file(sr, f"{row['run_id']}-answer", text), "reason": "answer"}
        ap.pop("processed", None)
        if store.transition(row["run_id"], ["waiting"], "queued", wait_reason=None, start_args=sa):
            for a in answers:
                hitl.mark_consumed(sr, a["id"])
            out["answered"].append({"run_id": row["run_id"], "items": [a["id"] for a in answers]})


def _interrupted(sr: Path, store: RunStore, items: _Items, cfg: dict, out: dict) -> None:
    cap = int((cfg.get("resume") or {}).get("max_attempts", 3))
    for row in _rows(store, "interrupted"):
        sa = _sa(row)
        ap = _ap(sa)
        n = int(ap.get("crash_attempts", 0))
        if n >= cap:
            _escalate(store, items, row, "resume_attempts", out)
            continue
        if _git_branch(row.get("worktree")) is None or row.get("branch") is None:
            _escalate(store, items, row, "head_unreadable", out)
            continue
        if _git_branch(row.get("worktree")) != row["branch"]:
            _escalate(store, items, row, "head_moved", out)
            continue
        ap["crash_attempts"] = n + 1
        ap["resume"] = {"prompt_file": _prompt_file(sr, f"{row['run_id']}-resume{n + 1}", RESUME_PREAMBLE),
                        "reason": "crash"}
        ap.pop("processed", None)
        if store.transition(row["run_id"], ["interrupted"], "queued", start_args=sa):
            out["requeued"].append({"run_id": row["run_id"], "attempt": n + 1})


# -- launching -------------------------------------------------------------------------------


def default_launcher(sr: Path) -> Callable[[list[str], str], int]:
    """Start `delivery.py <args>` detached in its own session; stdout and stderr go to a log."""
    def launch(args: list[str], name: str) -> int:
        logs = _private_dir(ap_dir(sr) / "logs")
        with open(logs / f"{name}.log", "ab") as log:
            proc = subprocess.Popen(
                [sys.executable, str(HERE / "delivery.py"), *args], stdin=subprocess.DEVNULL, stdout=log,
                stderr=log, start_new_session=True, env={**os.environ, "LOOME_STATE_ROOT": str(sr)})
        return proc.pid
    return launch


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.") or "item"


def _worktree_add(repo: Path, path: Path, branch: str) -> None:
    base = subprocess.run(["git", "-C", str(repo), "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD"],
                          capture_output=True, text=True, timeout=15).stdout.strip() or "HEAD"
    path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", branch, str(path), base],
                          capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise AutopilotError("git worktree add failed", "invalid")


class _Ctx:
    """Everything the launch phase shares."""

    def __init__(self, sr, store, cfg, items, ctx, launcher, intake_start, resolve_repo, sched_cfg, now, out):
        self.sr, self.store, self.cfg, self.items, self.hitl_ctx = sr, store, cfg, items, ctx
        self.launcher, self.intake_start, self.resolve_repo = launcher, intake_start, resolve_repo
        self.sched_cfg, self.now, self.out = sched_cfg, now, out
        self.reserved = {"background": 0, "chat": 0}

    def limit(self, kind: str) -> int:
        return int((self.cfg.get("slots") or {}).get(kind, 1)) - self.reserved[kind]


def _prepare_item_row(c: _Ctx, row: dict, sa: dict) -> None:
    """Worktree and branch, `intake start` (the T2 exception), prompt file: raises on failure."""
    item = _ap(sa)["item"]
    repo = c.resolve_repo(item["repos"][0]) if c.resolve_repo else None
    if repo is None:
        raise AutopilotError("repo not resolvable", "no_repo")
    key = _slug(str(item.get("alias") or item["id"]))
    branch = f"autopilot/{key}"
    path = ap_dir(c.sr) / "worktrees" / f"{_slug(item['repos'][0])}-{key}"
    try:
        _worktree_add(repo, path, branch)
    except AutopilotError:
        branch = f"autopilot/{key}-{row['run_id'][-6:]}"
        path = ap_dir(c.sr) / "worktrees" / f"{_slug(item['repos'][0])}-{key}-{row['run_id'][-6:]}"
        _worktree_add(repo, path, branch)
    c.store.set_fields(row["run_id"], worktree=str(path), branch=branch)
    if c.intake_start is None:
        raise AutopilotError("no intake start hook", "intake_start_failed")
    _log(c.sr, "t2_exception", what="intake start", item=item["id"], run_id=row["run_id"],
         note="creates and pushes the shared iteration record")
    c.out["t2_exceptions"].append({"what": "intake start", "item": item["id"]})
    c.intake_start(item["id"], key)
    summary = f"Summary: {item['summary']}\n" if item.get("summary") else ""
    pfile = _prompt_file(c.sr, row["run_id"], BACKGROUND_PROMPT.format(
        ref=item.get("alias") or item["id"], kind=item.get("kind") or "work", title=item.get("title") or "",
        summary=summary))
    sa.update(cwd=str(path), prompt_file=pfile, write_access=True)
    if item.get("kind") in ((c.sched_cfg or {}).get("kind_task_type") or {}):
        sa["kind"] = item["kind"]
    else:
        sa.setdefault("task_type", "implement")
    c.store.set_fields(row["run_id"], start_args=sa)


def _start_args_for(row: dict, sa: dict) -> list[str]:
    argv = ["run", "start", "--run-id", row["run_id"], "--cwd", sa["cwd"], "--prompt-file", sa["prompt_file"]]
    if sa.get("kind"):
        argv += ["--kind", sa["kind"]]
    else:
        argv += ["--task-type", str(sa.get("task_type") or "implement")]
    if row.get("intake_ref"):
        argv += ["--intake", row["intake_ref"]]
    if sa.get("write_access") is not None:
        argv.append("--write" if sa["write_access"] else "--no-write")
    if sa.get("timeout"):
        argv += ["--timeout", str(int(sa["timeout"]))]
    if sa.get("tools"):
        argv += ["--tools", ",".join(sa["tools"])]
    return argv


def _fail_row(c: _Ctx, row: dict, code: str) -> None:
    c.store.transition(row["run_id"], ["running", "queued"], "manual", error_code=code, error_detail=code)
    c.out["manual"].append({"run_id": row["run_id"], "code": code})


def _launch_row(c: _Ctx, row: dict) -> bool:
    """Claim a queued row under its slot kind and start or resume it detached. False: no slot."""
    sa = _sa(row)
    ap = _ap(sa)
    resume = ap.get("resume")
    if not resume and not sa.get("cwd") and not ap.get("item"):
        _fail_row(c, row, "no_start_args")
        return False
    kind = _slot_kind(row)
    if not slots.acquire(c.store, row["run_id"], kind, c.limit(kind), error_code=None, error_detail=None):
        return False
    ap.pop("resume", None)
    ap.pop("processed", None)
    c.store.set_fields(row["run_id"], start_args=sa)
    try:
        if resume:
            pid = c.launcher(["run", "resume", "--run-id", row["run_id"], "--prompt-file", resume["prompt_file"]],
                             row["run_id"])
            c.out["started"].append({"run_id": row["run_id"], "mode": "resume", "reason": resume.get("reason")})
        else:
            if "item" in ap and not sa.get("cwd"):
                _prepare_item_row(c, row, sa)
            pid = c.launcher(_start_args_for(c.store.get_run(row["run_id"]), sa), row["run_id"])
            c.out["started"].append({"run_id": row["run_id"], "mode": "start", "kind": row.get("kind")})
            if row.get("kind") == "chat":
                _chat_notice(c, row, sa)
    except AutopilotError as exc:
        _fail_row(c, row, exc.code)
    except Exception as exc:  # noqa: BLE001 - never leave a claimed row `running` without a process
        _log(c.sr, "launch_failed", run_id=row["run_id"], error=f"{type(exc).__name__}: {exc}")
        _fail_row(c, row, "spawn_failed")
    return True


def _chat_notice(c: _Ctx, row: dict, sa: dict) -> None:
    """Tell the chat thread the queued run has started, through the outlet contract (`reply`)."""
    origin = sa.get("origin")
    if not (isinstance(origin, dict) and origin.get("kind") == hitl.ORIGIN_CHAT):
        return
    try:
        item = hitl.open_item(c.sr, hitl_type="clarification", title="Your request has started",
                              body=CHAT_START_NOTICE, choices=["ok"], origin=origin, gate="chat_start", now=c.now)
        hitl.answer(c.sr, item["id"], "ok", text=CHAT_START_NOTICE, by="autopilot:notice", **c.hitl_ctx)
    except Exception as exc:  # noqa: BLE001 - the run is already started; the reply is best effort
        c.out["warnings"].append(f"chat notice for {row['run_id']} failed: {type(exc).__name__}: {exc}")


def _quota_resume(c: _Ctx) -> None:
    """At most one quota resume per tick, detached. Quota attempts and jitter are not ours."""
    import quota_runs
    sched = c.sched_cfg
    if sched is None:
        return
    try:
        due = quota_runs.resume_due(c.sr, sched, dry_run=True, now=c.now)
    except Exception as exc:  # noqa: BLE001
        c.out["warnings"].append(f"quota resume check failed: {type(exc).__name__}: {exc}")
        return
    free = c.limit("background") - c.store.count("background")
    if due.get("escalated") or (due.get("due") and free > 0):
        try:
            c.launcher(["run", "resume-due"], "resume-due")
        except OSError as exc:
            c.out["warnings"].append(f"resume-due not started: {exc}")
            return
        c.out["quota_resume"] = {"due": due["due"], "escalated": due["escalated"]}
        if due["due"]:
            c.reserved["background"] += 1


def _new_background(c: _Ctx, ready: Callable[[], list[dict]] | None) -> None:
    if ready is None:
        return
    while c.limit("background") - c.store.count("background") > 0:
        busy = {r.get("intake_ref") for s in OPEN_STATUSES for r in _rows(c.store, s)}
        picked = None
        try:
            candidates = ready()
        except Exception as exc:  # noqa: BLE001
            c.out["warnings"].append(f"intake not readable: {type(exc).__name__}: {exc}")
            return
        for item in candidates:
            if item["id"] in busy:
                continue
            repos = item.get("repos") or []
            if len(repos) != 1:
                c.out["skipped"].append({"item": item["id"], "reason": "needs_exactly_one_repo"})
                continue
            if c.resolve_repo is None or c.resolve_repo(repos[0]) is None:
                c.out["skipped"].append({"item": item["id"], "reason": "repo_not_resolvable"})
                continue
            picked = item
            break
        if picked is None:
            return
        run_id = f"run-{c.now.strftime('%Y%m%d%H%M%S')}-{os.urandom(3).hex()}"
        c.store.create_run(run_id, kind="background", status="queued", intake_ref=picked["id"],
                           task_type="implement", start_args={"autopilot": {"item": {
                               k: picked.get(k) for k in ("id", "alias", "title", "kind", "summary", "repos")}}})
        if not _launch_row(c, c.store.get_run(run_id)):
            return


def _finished(sr: Path, store: RunStore, items: _Items, out: dict) -> None:
    """Rows that ended since the last tick: denials -> GATE items, ready -> H4, manual -> H6."""
    for status in ("ready", "manual", "waiting"):
        for row in _rows(store, status):
            sa = _sa(row)
            ap = _ap(sa)
            if ap.get("processed") == status:
                continue
            opened = []
            denials = [{**d, "_class": classify_denial(d)} for d in sa.get("denials") or [] if isinstance(d, dict)]
            gated = [d for d in denials if d["_class"] in ("EQ", "GATE")]
            if gated:
                opened.append(items.gate(row, gated)["id"])
            out["denials"].extend({"run_id": row["run_id"], "tool": d.get("tool"), "class": d["_class"]}
                                  for d in denials)
            if status == "ready" and row.get("kind") == "background":
                opened.append(items.h4(row)["id"])
            elif status == "manual":
                opened.append(items.h6(row, row.get("error_code") or "manual")["id"])
            ap["processed"] = status
            ap["items"] = [*ap.get("items", []), *opened]
            store.set_fields(row["run_id"], start_args=sa)


# -- the tick ---------------------------------------------------------------------------------


def tick(state_root: Path | str, *, now: dt.datetime | None = None, reader: Any = None,
         hitl_ctx: dict | None = None, launcher: Callable[[list[str], str], int] | None = None,
         intake_ready: Callable[[], list[dict]] | None = None,
         intake_start: Callable[[str, str], Any] | None = None,
         resolve_repo: Callable[[str], Path | None] | None = None,
         sched_cfg: dict | None = None) -> dict:
    """Run one tick under an exclusive flock; a busy lock returns `{"busy": True}` (exit 0)."""
    sr = Path(state_root)
    _private_dir(ap_dir(sr))
    fd = os.open(str(ap_dir(sr) / "tick.lock"), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"busy": True, "message": "another tick running"}
        return _tick(sr, now or _utcnow(), reader, hitl_ctx or {}, launcher, intake_ready, intake_start,
                     resolve_repo, sched_cfg)
    finally:
        os.close(fd)  # closing releases the flock


def _tick(sr, now, reader, ctx, launcher, intake_ready, intake_start, resolve_repo, sched_cfg) -> dict:
    out: dict[str, Any] = {
        "busy": False, "at": _iso(now), "wake_consumed": wake.consume(sr), "enabled": False,
        "interrupted": [], "manual": [], "requeued": [], "answered": [], "defaults_applied": [],
        "started": [], "skipped": [], "denials": [], "items_opened": [], "t2_exceptions": [],
        "quota_resume": None, "admission": None, "warnings": []}
    try:
        cfg = autopilot_config.load(sr)
    except autopilot_config.AutopilotConfigError as exc:
        out["warnings"].append(str(exc))
        cfg = {**autopilot_config.DEFAULTS, "enabled": False}
    out["enabled"] = bool(cfg.get("enabled"))
    if out["enabled"]:
        store = RunStore(default_db_path(sr))
        items = _Items(sr, ctx, now)
        _check_liveness(store, now, reader, out)
    _apply_defaults(sr, ctx, now, out)
    if out["enabled"]:
        _answered_waits(sr, store, out)
        _interrupted(sr, store, items, cfg, out)
        decision = admission.check("background", state_root=sr, config=cfg, reader=reader, record=True, now=now)
        out["admission"] = {"admit": decision.admit, "reasons": decision.reasons}
        if decision.admit:
            if sched_cfg is None:
                try:
                    import quota_runs
                    sched_cfg = quota_runs.load_config()
                except Exception as exc:  # noqa: BLE001 - quota resumes are skipped, the rest goes on
                    out["warnings"].append(f"scheduling config unusable: {exc}")
            c = _Ctx(sr, store, cfg, items, ctx, launcher or default_launcher(sr), intake_start, resolve_repo,
                     sched_cfg, now, out)
            _quota_resume(c)
            for row in _rows(store, "queued"):  # resumes and bot-queued chat runs first
                _launch_row(c, row)
            _new_background(c, intake_ready)
        _finished(sr, store, items, out)
        out["items_opened"] = items.opened
    try:
        out["flushed"] = hitl.flush(sr, **ctx)
    except Exception as exc:  # noqa: BLE001
        out["warnings"].append(f"hitl flush failed: {type(exc).__name__}: {exc}")
    _write_private(last_tick_path(sr), json.dumps(
        {"at": out["at"], "enabled": out["enabled"], "admission": out["admission"],
         "started": len(out["started"]), "interrupted": len(out["interrupted"]),
         "warnings": out["warnings"]}))
    return out


# -- status (read-only) ---------------------------------------------------------------------------


def status(state_root: Path | str, *, reader: Any = None, now: dt.datetime | None = None) -> dict:
    """One-screen view. Writes nothing: no migration, no lock file, `record=False`, read-only DB."""
    sr = Path(state_root)
    cfg = autopilot_config.load(sr)
    decision = admission.check("background", state_root=sr, config=cfg, reader=reader, record=False, now=now)
    rows: list[dict] = []
    db = default_db_path(sr)
    if db.is_file():
        rows = RunStore(db, read_only=True).list_runs(limit=BIG)
    by_status: dict[str, list[dict]] = {}
    for r in rows:
        by_status.setdefault(r["status"], []).append(
            {k: r.get(k) for k in ("run_id", "kind", "intake_ref", "branch", "wait_reason", "error_code")})
    used = {k: sum(1 for r in rows if r["status"] == "running" and _slot_kind(r) == k) for k in ("background", "chat")}
    open_items = hitl.list_items(sr, status="open")
    out = {
        "enabled": bool(cfg.get("enabled")),
        "admission": {"admit": decision.admit, "reasons": decision.reasons},
        "slots": {k: {"used": used[k], "limit": int((cfg.get("slots") or {}).get(k, 0))} for k in used},
        "runs": by_status,
        "hitl": {"open": len(open_items),
                 "first": [{"id": i["id"], "title": i["title"], "choices": i.get("choices") or []}
                           for i in open_items[:5]]},
        "last_tick": _read_last_tick(sr),
    }
    out["text"] = render_status(out)
    return out


def render_status(s: dict) -> str:
    lines = [f"autopilot: {'enabled' if s['enabled'] else 'disabled'}",
             "admission: " + ("admit" if s["admission"]["admit"] else "PAUSE")
             + "".join(f"\n  - {r}" for r in s["admission"]["reasons"]),
             "slots: " + ", ".join(f"{k} {v['used']}/{v['limit']}" for k, v in s["slots"].items())]
    for st, rs in s["runs"].items():
        lines.append(f"{st}: {len(rs)}")
        lines += [f"  {r['run_id']} {r['intake_ref'] or '-'} {r['branch'] or '-'} {r['wait_reason'] or ''}".rstrip()
                  for r in rs]
    lines.append(f"HITL open: {s['hitl']['open']}")
    lines += [f"  {i['id']} {i['title']} [{' / '.join(i['choices'])}]" for i in s["hitl"]["first"]]
    lt = s["last_tick"]
    lines.append(f"last tick: {lt['at'] if lt else 'never'}")
    return "\n".join(lines)


# -- trigger (print only) ---------------------------------------------------------------------------


def trigger_template(adapters_root: Path | None = None) -> Path:
    """The platform job template: $LOOME_AUTOPILOT_TRIGGER, else the one installed adapter's."""
    env = os.environ.get(TRIGGER_ENV)
    if env:
        path = Path(env).expanduser()
        if not path.is_file():
            raise AutopilotError(f"{TRIGGER_ENV} points to a missing file: {path}")
        return path
    root = Path(adapters_root) if adapters_root else Path(os.environ.get("LOOME_ADAPTERS_ROOT") or LOOME_ROOT / "adapters")
    found = sorted(p for p in root.glob("*/trigger/*.template") if p.is_file())
    if len(found) != 1:
        names = ", ".join(str(p) for p in found) or "(none installed)"
        raise AutopilotError(f"expected exactly one trigger template, found: {names}; set {TRIGGER_ENV}")
    return found[0]


def render_trigger(state_root: Path | str, *, workdir: Path | str | None = None,
                   adapters_root: Path | None = None) -> str:
    """The job text with absolute paths filled in. Prints only; nothing is installed."""
    sr = Path(state_root).resolve()
    values = {
        "PYTHON": sys.executable, "DELIVERY": str(HERE / "delivery.py"), "WAKE_DIR": str(wake.wake_dir(sr)),
        "STATE_ROOT": str(sr), "HOME": str(Path.home()), "USER": os.environ.get("USER") or Path.home().name,
        "LOG_DIR": str(ap_dir(sr) / "logs"), "WORKDIR": str(workdir or Path.home()),
    }
    text = trigger_template(adapters_root).read_text(encoding="utf-8")
    for key, value in values.items():
        text = text.replace(f"@{key}@", escape(value))
    return text
