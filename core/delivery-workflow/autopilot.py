"""Autopilot tick and status (docs/design/autopilot-and-hitl-loop.md, sections 3-6 and 8).

Standard library only. The tick is a zero-token command: it holds an exclusive flock for its
whole run, consumes wake files, detects dead runs, applies HITL deadline defaults, turns answers
into resumes, and (after admission) starts queued and new work. It never runs an agent itself:
every start or resume is a detached `delivery.py run ...` process, so the tick does not block.

Core names no host, channel or platform. Anything that touches the data store, the project
repositories or the process launcher comes in as a callable (wired in delivery.py); the run
table, slots, admission and HITL store are the shared core modules.

Run statuses: queued, running, waiting, interrupted, ready, manual. Each tick-owned field of a
row lives under `start_args["autopilot"]`: `nonce` (the launch the row was claimed for: only that
launcher may adopt the row and write its end state), `launcher` (its process identity),
`crash_attempts` (crash resumes, separate from the quota attempts of
`delivery.scheduling.auto_continue`), `resume` (a queued row that resumes a session), `item` (an
intake item a queued row will start), `base` (the commit the run branched from), `processed` (the
status whose HITL items were already opened), `items` (their ids), `answered` (answer items
already consumed) and `outcome` (what the run said about itself when it last stopped, run_outcome.py).

Run control (`run send|stop|retry`, thin writers; the tick does the resuming): `send` drops a
message file under `autopilot/inbox/<run_id>/` plus a wake file, and the `messages` phase turns the
queued messages of a stopped row into a resume prompt; `retry` re-queues a failed, manual or
interrupted row; `stop` marks a running row `manual` (code `stopped`) before it signals the process.

A ready branch of loome's own repository with `delivery.repositories.<repo>.auto_accept` enabled
is applied by the `self_apply` hook (self_apply.py, D-4ba728c7) instead of waiting for acceptance,
once its check and an independent review pass (D-2d0de44c); H4 opens only when one of them or a
later step stops it. A branch of another repository goes through the `accept` hook (acceptance.py): when its work item's
review gate is `auto`, a clean verdict accepts it without merging; when its review gate is `required`
(and `auto_accept` is not explicitly `false`), read-only pre-review runs before opening H4 and attaches
its verdict to the H4 card. H4 opens when a person must accept (with pre-review attached) or the verdict
is not clean.

Only background rows are the tick's. Bot-queued chat runs are left alone for now: starting or
resuming one needs a later step that delivers the final reply (the run table keeps no result
text yet), so the tick never starts them (known gap, design section 9).
"""

from __future__ import annotations

from collections import Counter
import copy
import datetime as dt
import fcntl
import hashlib
import importlib.util
import inspect
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
for _path in (str(HERE), str(LOOME_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)
_STORE_DIR = HERE.parent / "store"
if str(_STORE_DIR) not in sys.path:
    sys.path.append(str(_STORE_DIR))
import model as store_model  # noqa: E402

import branch_sync  # noqa: E402
import config as delivery_config  # noqa: E402
import env_health  # noqa: E402
import evolve as evolve_mod  # noqa: E402
import media as media_mod  # noqa: E402
import ready_reconcile  # noqa: E402
import run_outcome  # noqa: E402
import stale_guardrails  # noqa: E402
import telemetry_triage  # noqa: E402
import worktree_bind  # noqa: E402
import worktree_bootstrap  # noqa: E402
import worktree_gc  # noqa: E402
from core.handoff import hitl, structured_hitl  # noqa: E402
from core.orchestration import OrchestrationError, resolve_backend_id  # noqa: E402
from core.workflow import admission, autopilot_config, external_wait, failure_triage, liveness, plugins, scheduled_task, scheduling_history, slot_sizing, slots, starvation, stops, wake, worktree_state  # noqa: E402
from core.runner.registry import discover_runners  # noqa: E402
from core.workflow.run_store import EXTERNAL_WAIT_REASON, TIMED_WAITS, RunStore, default_db_path  # noqa: E402

BIG = 100000
DEV_TIMEOUT = 3600              # seconds an item run may take; the same value on every resume
PREP_TIMEOUT = 900              # seconds a read-only prep run may take
PREP_MAX_CONTEXT_REPOS = autopilot_config.DEFAULTS["prep_max_context_repos"]      # max registered business repos auto-mounted when item.repos is empty
KEEP_DAYS = 14                  # prompts and logs older than this are pruned
MAX_PREPARE_FAILURES = 3        # consecutive clone or prepare failures before the owner is asked
REPO_UNRESOLVABLE_NOTICE_THRESHOLD = 3  # consecutive ticks before a deduped notice is opened
AUTO_CONTINUE_SELF_APPLY_CODES = frozenset({"check_failed", "review_must_fix"})
AUTO_CONTINUE_ACCEPT_CODES = frozenset({"review_must_fix"})
AUTO_CONTINUE_MAX_DETAIL = 2000
AUTO_CONTINUE_MAX_REVIEW_BYTES = 131072
STARTING_GRACE_S = 300          # a claimed background row may have no pid for this long
HEARTBEAT_WARN_S = 3600         # a running row untouched for this long only warns
OPEN_STATUSES = ("queued", "running", "waiting", "interrupted", "manual")
RESUME_PREAMBLE = ("Your previous process stopped unexpectedly. Run `git status` to read the worktree "
                   "state, then continue from the step that failed.")
NOTICE = "autopilot_notice"     # `origin.purpose` of items that are information, not a resume answer
TRIGGER_ENV = "LOOME_AUTOPILOT_TRIGGER"
EXEC_QUEUE_ENV = "LOOME_EXEC_QUEUE_RUNNER"
ACTIVE_SELF_APPLY_FILE = "active-self-apply.json"
ACTIVE_SELF_APPLY_DIR = "active-self-apply"
SELF_APPLY_GROUP = "tests"
SELF_APPLY_TIMEOUT = 7200

BACKGROUND_PROMPT = """\
Implement this ready work item up to "branch ready, not pushed".

Item: {ref} ({type})
Title: {title}
{summary}
Rules for this run:
- Steps: read the item and the code it touches; implement it in this directory, on the branch you are
  on; run the repository's tests; commit locally.
- When Attached media or issue links are listed above, inspect EVERY materialized image and video/storyboard with your file-read tool before coding.
- Do not push, merge, deploy, or send anything outside this worktree. A request that needs one of
  those is a decision for the owner: stop and say so in your final report.
- Edit files with file-edit/write tools and read or search them with file-read/search tools, not with a shell
  heredoc or a one-line interpreter script. A script with several steps goes in a file under `.tmp/`
  in this directory (written with a file-write tool, not committed) and runs as one plain command. Keep each shell
  command to one simple command, with `git -C` and paths inside this directory instead of `cd` chains.
- If a command is denied only because of its shape (a heredoc, a chain, a pipe), redo that same work
  with file-edit/write/read/search tools, or as one plain command. If a denial concerns a push, the network, a
  path outside this directory, credentials, irreversible deletion, a permission change or any other
  gated effect, never look for another way to the same effect: stop that step, carry on with independent
  work and say so in your final report.
- Lateral sibling survey (mandatory): before finishing, check the same module, other clients/ends, related interfaces, and (when read-only access is available in this session) the configured external task platform for sibling or duplicate issues. Inspect and fix clearly confirmed same-cause siblings together when they are in scope (and note deduplicated/related refs in the report without creating duplicate items); leave unrelated changes untouched. If you discover uncertain or ambiguous candidate sibling issues or duplicates, do not silently ignore them or open new tickets: set `outcome` to `needs_decision` and add each as a clear question in `needs` of the result file so it reaches the owner via HITL.
- Match verification to the input issue/requirement surface (D-42c54d5c): issues raised on or specifying a UI/user-visible surface require real-UI verification with proof even when the fix is backend-only, config-only, or a DB/data migration; if this headless worktree cannot run the real UI, record the unexecutable UI verification gap in `summary` and the final report without claiming the UI issue verified, keeping `left: []` once all local code and tests are complete (use `outcome: "blocked"` with `needs` only if missing UI verification blocks handoff).
- Verification screenshots (D-abeab6d2): when this item includes input screenshot(s) or involves UI changes and you capture post-fix verification screenshot(s), list their relative path(s) inside this worktree in `.loome-result.json`'s `screenshots` array so completion callbacks can attach them automatically (never re-list input screenshots).
- Finish with a short report: what changed, which tests ran, what is left (including sibling survey findings).
""" + run_outcome.RULES.replace("{", "{{").replace("}", "}}")

REPRO_RESULT = ".loome-repro.json"  # a repro run's result, in its clone's root; the tick reads it
MAX_RESULT_BYTES = 16384
MAX_EVIDENCE = 4000
MAX_RESULT_NOTE = 500  # characters kept of a result's `environment` and `needs`
REPRO_PROMPT = """\
Reproduce this reported bug. Do not fix it.

Item: {ref} (bug)
Title: {title}
{summary}
Rules for this run:
- Follow the "Reproduce" step of the delivery workflow's bug workflow: set up the environment from the
  report and reproduce the problem with a script or a failing test in this directory, on the branch
  you are on. This directory is removed after the run, so the evidence must hold the script or test
  itself (short), not only its path.
- When Attached media or issue links are listed above, inspect EVERY materialized image and video/storyboard with your file-read tool before reproducing.
- If the real database, service, account or device is not available here, reproduce the fault with a unit
  test or a stub that creates the reported condition; that is the preferred way, not a fallback.
- End by writing the file `{result}` in this directory's root (do not commit it), one JSON object with
  the `outcome` that is true, and nothing else in that file:
  {{"outcome": "reproduced", "evidence": "<the script or failing test, the command that shows the failure
  and what it printed>", "environment": "<what it ran in: versions, stubs, data>"}}
  {{"outcome": "not_reproduced", "evidence": "<each thing you ran and what it showed>", "environment": "…"}}
  {{"outcome": "blocked", "needs": [{{"kind": "access", "question": "<what is missing, in a few words>"}}],
  "evidence": "<what you tried and saw>"}}
  (`kind` is decision, info, access or permission; one entry for each missing thing)
  Optional fields when discovered during reproduction: "repos": ["<repo-name>"], "branch": "<branch-name>".
- If `repos` was empty and business repositories were auto-mounted in this workspace, inspect those
  repositories and workspace PRD/docs first, run your reproduction inside the implicated repository
  directory, and report the actual `"repos"` and `"branch"` in `{result}`. Do not report `blocked`
  merely because the item did not pre-populate `repos` when the relevant repository is present here.
- `not_reproduced` triggers AI evidence verification before any decline. Use it only when you ran the reported steps, or a test
  that creates the reported condition, to the end and the fault did not appear. Reading the code is not a
  run. A stub that cannot show the reported condition proves nothing.
- `blocked` is for everything that kept you from such a run: a missing database, credential, device or
  external service that no unit or stubbed test can stand in for, a denied command, a setup that does not
  build, steps too unclear to run, or a reported branch or version that is not in this directory. When in
  doubt between the two, it is `blocked`.
- Do not change the work item, push, merge, deploy, or send anything outside this worktree.
- Edit files with file-edit/write tools and read or search them with file-read/search tools, not with a shell
  heredoc or a one-line interpreter script. A script with several steps goes in a file under `.tmp/`
  in this directory (written with a file-write tool, not committed) and runs as one plain command. Keep each shell
  command to one simple command, with `git -C` and paths inside this directory instead of `cd` chains.
- If a command is denied only because of its shape (a heredoc, a chain, a pipe), redo that same work
  with file-edit/write/read/search tools, or as one plain command. If a denial concerns a push, the network, a
  path outside this directory, credentials, irreversible deletion, a permission change or any other
  gated effect, never look for another way to the same effect: stop that step, carry on with independent
  work and say so in your final report.
- Finish with a short report: the outcome, and how you got it.
"""

PREP_PROMPT = """\
Preprocess and digest this work item using read-only inspection only. Do NOT modify or create any files,
and do NOT run any shell commands or external tools.

Item: {ref} ({type}, status: {status}, prep_kind: {prep_kind})
Title: {title}
{summary}
{context}
Rules for this run:
- Inspect only the files in this workspace using read/search tools. Do NOT write files, commit, push,
  or invoke shell commands.
- [PREP-SINGLE-SHOT] (must, always): This is a single-shot headless read-only worker; do NOT call `invoke_subagent`, spawn subagents, or delegate asynchronously. Complete all inspection directly yourself and emit the final fenced JSON block in this single turn.
- When Attached media or issue links are listed above, inspect EVERY materialized image and video/storyboard with your file-read tool before digesting or proposing a decision.
- Keep all output concise. Your ENTIRE final response must end with a single fenced JSON block
  (```json ... ```) matching this schema, with nothing after it:
  {{"type": "{prep_kind}",
    "summary": "<concise conclusion in <= 300 characters>",
    "confidence": "high" | "medium" | "low",
    "basis": "{basis}",
    "item_type": "epic" | "feature" | "bug" | "improvement" | "chore" | "task",
    "repos": {repos_json},
    "branch": "<target branch name or null>",
    "digest": {{
      "group": "<short group label or null>",
      "duplicate_of": null,
      "attach_to": null,
      "parent": null,
      "relates": [],
      "derived_from": [],
      "depends_on": [],
      "blocks_release": [],
      "warns_release": [],
      "type": null,
      "priority": "P0" | "P1" | "P2" | "P3" | null,
      "decision": "accept" | "defer" | "decline" | "duplicate" | "needs_info" | null,
      "reason": "<one sentence or null>"
    }},
    "questions": ["<at most 5 concise open questions for owner, each <= 200 chars>"],
    "suggested_decision": null,
    "suggested_priority": null,
    "already_implemented": false,
    "already_implemented_evidence": null,
    "decision_superseded": [],
    "repro_steps": "<for bugs: concise steps or unit test idea to reproduce; else null>",
    "detail_markdown": "<concise markdown notes on code locations, suspects/options, and evidence (<= 1500 chars)>"}}
- Only reference work_item IDs explicitly listed in Context above; leave ref lists empty if unsure.
- Check `Matched target-branch commits` and `Referenced decisions status` in Context (if present) against
  the actual files in this workspace:
  - Set `already_implemented` to `true`, `already_implemented_evidence` to the concrete commit SHA / file paths,
    and `confidence` to `"high"` when the item's core requirement is already implemented on the target branch
    and no referenced decision has a blocking supersede conflict.
  - When any referenced decision is marked superseded/deprecated/revoked or revised with conflicting direction,
    populate `decision_superseded` (`[{{"old_decision": "D-...", "new_decision": "D-...", "reason": "..."}}]`),
    do NOT mark the item as auto-closable without surfacing the conflict, and add a concise question in
    `questions` explaining the conflict.
- Lateral sibling survey (mandatory): proactively inspect the same module, other clients/ends, and related interfaces in this workspace (plus `Open and active work items` in Context) for sibling or duplicate issues. Because this read-only run has no shell or external tools, note external task platform verification as unchecked in `detail_markdown` when it cannot be inspected here.
- Check `Open and active work items` for duplicates: if this item reports the same bug/request
  or references the same external issue URL/ref as an existing open or active `in_progress`/`verifying` item, set
  `digest.decision` to `"duplicate"`, `digest.duplicate_of` (or `digest.attach_to`) to that item's ref,
  and `confidence` to `"high"` when clear.
- For confirmed same-cause siblings that are not duplicates, link them in `digest.relates` (only refs listed
  in Context) and list sibling code locations in `detail_markdown` so they are checked/fixed together.
- If this item is a child/sub-item of a parent work item (e.g. an epic such as `1.1.2`) listed in Context,
  set `digest.parent` to that parent's ref; if it is a follow-up, split, or extension of an existing work item
  or decision in Context, add that ref to `digest.derived_from`. Leave null/empty if unsure.
- For newly discovered uncertain or ambiguous candidate sibling or duplicate issues, do not silently drop
  them: add concise owner decision questions in `questions` (max 5) so they surface on the HITL card.
- If the item status is already `ready`, leave `digest.decision`, `digest.priority`,
  `suggested_decision`, and `suggested_priority` as null, and leave `questions` as `[]` unless a
  genuine blocking ambiguity prevents implementation.
- When `repos` was initially empty and business repositories were auto-mounted in this workspace,
  inspect the relevant business repository code and workspace PRD/docs first, populate `"repos"` and
  `"branch"` with the implicated repository and active branch, and record explicit current behavior,
  trigger conditions, and file/line evidence in `detail_markdown` before raising any question for the owner.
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


def intake_collect_path(sr: Path) -> Path:
    return ap_dir(sr) / "intake-collect.json"


def _read_intake_collect_state(sr: Path) -> dict[str, Any]:
    path = intake_collect_path(sr)
    if path.is_symlink() or not path.is_file():
        return {"projects": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {"projects": {}}
    if not isinstance(data, dict) or not isinstance(data.get("projects"), dict):
        return {"projects": {}}
    return data


def _write_intake_collect_state(sr: Path, state: dict[str, Any]) -> None:
    _write_private(intake_collect_path(sr), json.dumps(state, ensure_ascii=False, indent=2))


def ticked_within(sr: Path, seconds: float) -> bool:
    age = _age_s((_read_last_tick(sr) or {}).get("at"), dt.datetime.now(dt.timezone.utc))
    return age is not None and age <= seconds


def _read_last_tick(sr: Path) -> dict | None:
    try:
        data = json.loads(last_tick_path(sr).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# -- platform execution queue adapter & detached maintenance state --------------------------


def active_self_apply_path(sr: Path) -> Path:
    return ap_dir(sr) / ACTIVE_SELF_APPLY_FILE


def active_self_apply_dir(sr: Path) -> Path:
    return ap_dir(sr) / ACTIVE_SELF_APPLY_DIR


def active_self_apply_slot_path(sr: Path, run_id: str) -> Path:
    return active_self_apply_dir(sr) / f"{_slug(run_id)}.json"


_EXEC_QUEUE_CACHE: dict[tuple[str, int], Any] = {}


def _exec_queue_adapter(adapters_root: Path | None = None, *, pinned: bool = False):
    """Load the optional platform execution/queue adapter (`adapters/*/queue/*.py`).

    Caches the loaded module by `(resolved_path, mtime_ns)` so adapter-level caches
    persist across calls. When `pinned=True` (used on the self-apply path), ignores
    `LOOME_EXEC_QUEUE_RUNNER` and `LOOME_ADAPTERS_ROOT` and loads strictly from
    `LOOME_ROOT / "adapters"` (or an explicit `adapters_root` argument).
    Returns None when no adapter is installed or it cannot be loaded.
    """
    env = None if pinned else os.environ.get(EXEC_QUEUE_ENV)
    path: Path | None = None
    if env:
        candidate = Path(env).expanduser()
        if candidate.is_file() and not candidate.is_symlink():
            path = candidate.resolve()
    else:
        if pinned:
            root = Path(adapters_root) if adapters_root else LOOME_ROOT / "adapters"
        else:
            root = Path(adapters_root) if adapters_root else Path(os.environ.get("LOOME_ADAPTERS_ROOT") or LOOME_ROOT / "adapters")
        if root.is_dir():
            root_res = root.resolve()
            found: list[Path] = []
            for p in sorted(root.glob("*/queue/*.py")):
                if p.is_symlink() or not p.is_file() or p.name.startswith("_"):
                    continue
                try:
                    resolved = p.resolve()
                except OSError:
                    continue
                if resolved.is_relative_to(root_res):
                    found.append(resolved)
            if len(found) == 1:
                path = found[0]
    if path is None:
        return None
    try:
        cache_key = (str(path), path.stat().st_mtime_ns)
    except OSError:
        return None
    cached = _EXEC_QUEUE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        spec = importlib.util.spec_from_file_location(f"loome_exec_queue_{abs(hash(str(path)))}", path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        previous = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.dont_write_bytecode = previous
        _EXEC_QUEUE_CACHE[cache_key] = mod
        return mod
    except Exception:  # noqa: BLE001 - optional platform adapter must never break autopilot
        return None


def _wrap_background_cmd(argv: list[str], *, pinned: bool = False) -> list[str]:
    """Delegate background command QoS wrapping to the platform queue adapter when present."""
    adapter = _exec_queue_adapter(pinned=True) if pinned else _exec_queue_adapter()
    wrap = getattr(adapter, "wrap_background_cmd", None) if adapter is not None else None
    if callable(wrap):
        try:
            return list(wrap(list(argv)))
        except Exception:  # noqa: BLE001 - graceful fallback to unwrapped argv
            return list(argv)
    return list(argv)


def _is_valid_pid(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val > 0


def _terminate_pgid(pgid: Any, *, grace_s: float = 2.0, pinned: bool = False) -> None:
    """Best-effort process-group cleanup via the platform adapter or stdlib signals."""
    if not _is_valid_pid(pgid):
        return
    adapter = _exec_queue_adapter(pinned=True) if pinned else _exec_queue_adapter()
    fn = getattr(adapter, "terminate_process_group", None) if adapter is not None else None
    if callable(fn):
        try:
            fn(pgid, grace_s=grace_s)
            return
        except Exception:  # noqa: BLE001
            pass
    try:
        if pgid == os.getpgrp():
            return
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        return
    deadline = time.monotonic() + max(0.0, grace_s)
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError, OSError):
            return
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _write_private_nofollow(path: Path, text: str) -> Path:
    if path.is_symlink():
        raise OSError(f"refusing to overwrite symlink {path}")
    _private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        if path.is_symlink():
            raise OSError(f"refusing to overwrite symlink {path}")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def _read_json_nofollow_dict(path: Path) -> dict | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read_active_self_apply_all_raw(sr: Path) -> list[dict]:
    items: list[dict] = []
    seen_ids: set[str] = set()
    slot_dir = active_self_apply_dir(sr)
    if not slot_dir.is_symlink() and slot_dir.is_dir():
        for entry in sorted(slot_dir.glob("*.json")):
            data = _read_json_nofollow_dict(entry)
            if data is not None:
                rid = str(data.get("run_id") or "")
                if rid:
                    seen_ids.add(rid)
                items.append(data)
    legacy = _read_json_nofollow_dict(active_self_apply_path(sr))
    if legacy is not None:
        rid = str(legacy.get("run_id") or "")
        if not rid or rid not in seen_ids:
            items.append(legacy)
    items.sort(key=lambda d: (str(d.get("started_at") or ""), str(d.get("run_id") or "")))
    return items


def _read_active_self_apply_raw(sr: Path) -> dict | None:
    items = _read_active_self_apply_all_raw(sr)
    return items[0] if items else None


def _inside_maintenance_dir(sr: Path, path: str | None) -> bool:
    """Whether `path` is strictly inside `<state-root>/autopilot/maintenance`."""
    if not path:
        return False
    root = (ap_dir(sr) / "maintenance").resolve()
    try:
        p = Path(path).expanduser().resolve()
    except OSError:
        return False
    return p != root and root in p.parents


def _clear_active_self_apply(sr: Path, raw: dict | None = None) -> None:
    legacy_path = active_self_apply_path(sr)
    if raw is None:
        try:
            if not legacy_path.is_symlink():
                legacy_path.unlink(missing_ok=True)
        except OSError:
            pass
        slot_dir = active_self_apply_dir(sr)
        if not slot_dir.is_symlink() and slot_dir.is_dir():
            for entry in slot_dir.glob("*.json"):
                try:
                    if not entry.is_symlink():
                        entry.unlink(missing_ok=True)
                except OSError:
                    pass
        return
    if isinstance(raw, dict):
        rid = raw.get("run_id")
        if rid:
            slot_p = active_self_apply_slot_path(sr, str(rid))
            try:
                if not slot_p.is_symlink():
                    slot_p.unlink(missing_ok=True)
            except OSError:
                pass
        sp_str = raw.get("state_path")
        if isinstance(sp_str, str) and sp_str:
            sp = Path(sp_str)
            try:
                sp_resolved = sp.resolve()
                if not sp.is_symlink() and (
                    sp_resolved == legacy_path.resolve()
                    or sp.parent.resolve() == active_self_apply_dir(sr).resolve()
                ):
                    sp.unlink(missing_ok=True)
            except OSError:
                pass
        legacy_raw = _read_json_nofollow_dict(legacy_path)
        if legacy_raw is not None and (not rid or legacy_raw.get("run_id") == rid):
            try:
                if not legacy_path.is_symlink():
                    legacy_path.unlink(missing_ok=True)
            except OSError:
                pass
        for key in ("result_path", "staging_path", "spec_path", "pre_head_path", "merge_target_path"):
            p_str = raw.get(key)
            if isinstance(p_str, str) and p_str:
                try:
                    p = Path(p_str)
                    if not p.is_symlink() and _inside_maintenance_dir(sr, str(p)):
                        p.unlink(missing_ok=True)
                except OSError:
                    pass


def _maintenance_view(raw: dict | None, now: dt.datetime | None = None,
                      *, reader: Any = None, liveness_state: str | None = None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    now_dt = now or _utcnow()
    started = raw.get("started_at")
    elapsed: int | None = None
    if isinstance(started, str) and started:
        age = _age_s(started, now_dt)
        if age is not None:
            elapsed = max(0, int(age))
    pid = raw.get("pid")
    if liveness_state is None:
        valid_pid = pid if _is_valid_pid(pid) else None
        recorded_boot = raw.get("boot_time")
        boot_now = liveness.boot_time(reader) if recorded_boot else None
        liveness_state = liveness.check_process(
            valid_pid,
            raw.get("pid_started_at"),
            recorded_boot=recorded_boot,
            current_boot=boot_now,
        )
    return {
        "kind": str(raw.get("kind") or "self-apply"),
        "run_id": raw.get("run_id"),
        "repo": raw.get("repo"),
        "repo_name": raw.get("repo_name"),
        "branch": raw.get("branch"),
        "pid": pid,
        "pgid": raw.get("pgid"),
        "started_at": started,
        "log_path": raw.get("log_path"),
        "alive": liveness_state != "exited",
        "liveness": liveness_state,
        "elapsed_s": elapsed,
    }


WEIGHT_BG = 1
WEIGHT_SELF_APPLY = 1
WEIGHT_FULL_SUITE = 2


def _read_active_batched_full_suites(sr: Path, now: dt.datetime | None = None) -> list[dict]:
    """Read-only scan for live detached batched full-suite workers."""
    del now  # kept for symmetry with `_read_active_self_applies`
    bfs_dir = _batched_full_suite_dir(sr)
    if bfs_dir.is_symlink() or not bfs_dir.is_dir():
        return []
    boot_now = liveness.boot_time(None)
    active: list[dict] = []
    for sp in sorted(bfs_dir.glob("*.json")):
        if sp.is_symlink():
            continue
        raw = _read_json_nofollow_dict(sp)
        if not raw:
            continue
        pid = raw.get("pid")
        valid_pid = pid if _is_valid_pid(pid) else None
        proc_state = liveness.check_process(
            valid_pid,
            raw.get("pid_started_at"),
            recorded_boot=raw.get("boot_time"),
            current_boot=boot_now,
        )
        if proc_state != "exited":
            active.append(raw)
    return active


def _compute_budget(
    cfg: dict | None,
    *,
    bg_limit: int,
    bg_running: int,
    self_apply_count: int,
    full_suite_count: int,
) -> dict[str, Any]:
    """Compute the unified weight budget across BG (1), self_apply (1), and batched_full_suite (2)."""
    override = cfg.get("weight_budget") if isinstance(cfg, dict) else None
    if isinstance(override, int) and not isinstance(override, bool) and override >= 1:
        total = override
    else:
        sa_cfg = (cfg or {}).get("self_apply") if isinstance(cfg, dict) else None
        sa_max = int(sa_cfg.get("max_parallel") or 1) if isinstance(sa_cfg, dict) else 1
        total = max(int(bg_limit), sa_max, 1)
    bg = max(0, int(bg_running))
    sa = max(0, int(self_apply_count))
    fs = max(0, int(full_suite_count))
    used = bg * WEIGHT_BG + sa * WEIGHT_SELF_APPLY + fs * WEIGHT_FULL_SUITE
    available = max(0, total - used)
    busy = bool(used >= total and (sa > 0 or fs > 0))
    return {
        "total": total,
        "used": used,
        "available": available,
        "bg": bg,
        "self_apply": sa,
        "full_suite": fs,
        "busy": busy,
    }


def _is_heavy_throttle(adm_payload: dict | None, *, decision: Any = None) -> bool:
    """True only for heavy admission throttling (thermal >= throttle level or latched CPU hysteresis).

    Light step-down (`throttle_severity == "light"`) does not defer maintenance or cap self-apply
    parallelism to 1 (D-b316daef). Legacy payloads with `level == "throttled"` and no explicit
    `throttle_severity` fall back to `max_background_slots <= 1` (or True when omitted or malformed).
    """
    def _cap_is_heavy(cap: Any) -> bool:
        if isinstance(cap, int) and not isinstance(cap, bool):
            return cap <= 1
        return True

    if decision is not None and getattr(decision, "level", None) is not None:
        if getattr(decision, "level", None) != "throttled":
            return False
        sev = getattr(decision, "throttle_severity", None)
        if sev == "light":
            return False
        if sev == "heavy":
            return True
        return _cap_is_heavy(getattr(decision, "max_background_slots", None))
    if not isinstance(adm_payload, dict) or adm_payload.get("level") != "throttled":
        return False
    sev = adm_payload.get("throttle_severity")
    if sev == "light":
        return False
    if sev == "heavy":
        return True
    return _cap_is_heavy(adm_payload.get("max_background_slots"))


def _admission_state(admission_payload: dict | None, budget: dict | None) -> str:
    """Return 4-state admission semantics: ok | busy | throttled | paused."""
    if not isinstance(admission_payload, dict):
        return "ok"
    if not admission_payload.get("admit", True) or admission_payload.get("level") == "paused":
        return "paused"
    if admission_payload.get("level") == "throttled":
        return "throttled"
    if isinstance(budget, dict) and budget.get("busy"):
        return "busy"
    return "ok"


def _refresh_out_budget(
    out: dict,
    *,
    bg_running: int | None = None,
    self_apply_count: int | None = None,
    full_suite_count: int | None = None,
    full_suite_delta: int = 0,
) -> None:
    """Update `out['budget']` and `out['admission']['state']` in-place when budget tracking is active."""
    b = out.get("budget")
    if not isinstance(b, dict):
        return
    if bg_running is not None:
        b["bg"] = max(0, int(bg_running))
    if self_apply_count is not None:
        b["self_apply"] = max(0, int(self_apply_count))
    if full_suite_count is not None:
        b["full_suite"] = max(0, int(full_suite_count))
    elif full_suite_delta:
        b["full_suite"] = max(0, int(b.get("full_suite") or 0) + int(full_suite_delta))
    b["used"] = (
        int(b.get("bg") or 0) * WEIGHT_BG
        + int(b.get("self_apply") or 0) * WEIGHT_SELF_APPLY
        + int(b.get("full_suite") or 0) * WEIGHT_FULL_SUITE
    )
    b["available"] = max(0, int(b.get("total") or 1) - b["used"])
    b["busy"] = bool(
        b["used"] >= int(b.get("total") or 1)
        and (int(b.get("self_apply") or 0) > 0 or int(b.get("full_suite") or 0) > 0)
    )
    if isinstance(out.get("admission"), dict):
        out["admission"]["state"] = _admission_state(out["admission"], b)


def _read_active_self_applies(sr: Path, now: dt.datetime | None = None, *, reader: Any = None) -> list[dict]:
    views: list[dict] = []
    for raw in _read_active_self_apply_all_raw(sr):
        res_path = raw.get("result_path")
        has_result = (
            isinstance(res_path, str)
            and bool(res_path)
            and not Path(res_path).is_symlink()
            and Path(res_path).is_file()
        )
        view = _maintenance_view(raw, now=now, reader=reader)
        if view is not None:
            if has_result:
                view["result_ready"] = True
            views.append(view)
    return views


def _read_active_maintenance(sr: Path, now: dt.datetime | None = None, *, reader: Any = None) -> dict | None:
    views = _read_active_self_applies(sr, now=now, reader=reader)
    return views[0] if views else None


def _is_loome_checkout_dir(path: str | Path) -> bool:
    p = Path(path)
    return (p / "install" / "loome.py").is_file() and (p / "core" / "router.md").is_file()


def _is_real_self_apply_for_tick(self_apply: Callable[..., dict | None] | None) -> bool:
    return (
        self_apply is not None
        and getattr(self_apply, "__module__", "") == "self_apply"
        and getattr(self_apply, "__name__", "") == "for_tick"
    )


def _should_run_self_apply_async(
    self_apply: Callable[..., dict | None] | None,
    repo: str,
    *,
    name: str | None = None,
) -> bool:
    """Use detached maintenance execution only for the real `self_apply.for_tick` on a loome checkout.

    Tests that pass mock/in-process callables keep the synchronous contract unchanged.
    Set `LOOME_SYNC_SELF_APPLY=1` to force synchronous execution.
    """
    if self_apply is None:
        return False
    if (os.environ.get("LOOME_SYNC_SELF_APPLY") or "").strip().lower() in ("1", "true", "yes"):
        return False
    if not _is_loome_checkout_dir(repo):
        return False
    if not _is_real_self_apply_for_tick(self_apply):
        return False
    import self_apply as self_apply_mod
    try:
        return bool(self_apply_mod.auto_accept_policy(repo, name=name).get("enabled"))
    except Exception:  # noqa: BLE001 - fail closed (disabled)
        return False


def _self_apply_lock_path(sr: Path) -> Path:
    return ap_dir(sr) / "self-apply.lock"


def _read_repo_main_head(repo: str | Path | None) -> str | None:
    """Return the commit SHA of `refs/heads/main` in `repo`, or None if unreadable."""
    if not repo:
        return None
    try:
        proc = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(repo), "rev-parse", "--verify", "refs/heads/main"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    sha = (proc.stdout or "").strip()
    return sha if proc.returncode == 0 and sha else None


def _attach_post_merge_sha(
    result: dict,
    repo: str | None,
    base_head: str | None,
    *,
    merge_target_path: str | Path | None = None,
) -> dict:
    """Preserve `sha` on synthesized self-apply failures if this slot's target merged."""
    if result.get("ok") or result.get("sha") or not repo:
        return result
    if merge_target_path:
        mp = Path(merge_target_path)
        if mp.is_symlink() or not mp.is_file():
            return result
        try:
            target_sha = mp.read_text(encoding="utf-8").strip()
        except OSError:
            return result
        if not re.fullmatch(r"[0-9a-fA-F]{40}", target_sha):
            return result
        try:
            proc = subprocess.run(
                ["git", "--no-replace-objects", "-C", str(repo), "merge-base", "--is-ancestor", target_sha, "refs/heads/main"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return result
        if proc.returncode == 0:
            return {**result, "sha": target_sha}
        return result
    if not base_head:
        return result
    current = _read_repo_main_head(repo)
    if current and current != base_head:
        return {**result, "sha": current}
    return result


def _read_pre_apply_head(sr: Path, meta: dict) -> str | None:
    """Return the locked pre-apply `main` HEAD if persisted, else fall back to `base_head`."""
    p_str = meta.get("pre_head_path")
    if isinstance(p_str, str) and p_str:
        p = Path(p_str)
        if not p.is_symlink() and _inside_maintenance_dir(sr, p_str) and p.is_file():
            try:
                sha = p.read_text(encoding="utf-8").strip()
                if sha:
                    return sha
            except OSError:
                pass
    base_head = meta.get("base_head")
    return base_head if isinstance(base_head, str) and base_head else None


def _read_json_dict_maintenance(sr: Path, p_str: Any) -> dict | None:
    if not isinstance(p_str, str) or not p_str:
        return None
    p = Path(p_str)
    if p.is_symlink() or not _inside_maintenance_dir(sr, p_str) or not p.is_file():
        return None
    try:
        loaded = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _self_apply_jobs_count(max_parallel: int) -> str:
    return str(max(2, min(8, (os.cpu_count() or 4) // max(1, max_parallel))))


def _poll_one_self_apply(
    sr: Path,
    raw: dict,
    now: dt.datetime | None = None,
    *,
    reader: Any = None,
) -> tuple[dict | None, dict | None]:
    """Inspect a single detached self-apply slot.

    Reaps `result_path` and clears the slot state as soon as THIS slot's worker process has
    exited (Stage B serializes merge/push/install via `self-apply.lock`, so an exited worker
    never overlaps another slot's Stage B).
    """
    pid = raw.get("pid")
    valid_pid = pid if _is_valid_pid(pid) else None
    recorded_boot = raw.get("boot_time")
    boot_now = liveness.boot_time(reader) if recorded_boot else None
    same_boot = not (recorded_boot and boot_now and recorded_boot != boot_now)
    if valid_pid is not None and same_boot:
        liveness.try_reap_child(valid_pid)
    state = liveness.check_process(
        valid_pid,
        raw.get("pid_started_at"),
        recorded_boot=recorded_boot,
        current_boot=boot_now,
    )
    res_path_str = raw.get("result_path")
    res_path = Path(res_path_str) if isinstance(res_path_str, str) and res_path_str else None
    has_result = res_path is not None and res_path.is_file() and not res_path.is_symlink()
    # If result_path is already written while the worker is exiting, wait briefly to avoid a 300s delay.
    if state == "live" and has_result:
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            if valid_pid is not None and same_boot:
                liveness.try_reap_child(valid_pid)
            state = liveness.check_process(
                valid_pid,
                raw.get("pid_started_at"),
                recorded_boot=recorded_boot,
                current_boot=boot_now,
            )
            if state == "exited":
                break
            time.sleep(0.05)
        if state != "exited":
            wake.drop(sr, f"self-apply-{_slug(str(raw.get('run_id') or 'job'))}")
    if state != "exited":
        return _maintenance_view(raw, now=now, reader=reader, liveness_state=state), None

    result = _read_json_dict_maintenance(sr, raw.get("result_path"))
    if result is None:
        result = _read_json_dict_maintenance(sr, raw.get("staging_path"))
    if result is not None:
        _clear_active_self_apply(sr, raw)
        return None, {"run_id": raw.get("run_id"), "repo": raw.get("repo"), "branch": raw.get("branch"), "result": result}

    pgid = raw.get("pgid")
    # Never signal a PGID across a reboot or when the original PID appears reused.
    if same_boot and _is_valid_pid(pgid) and (valid_pid is None or not liveness.pid_exists(valid_pid)):
        _terminate_pgid(pgid, grace_s=1.0, pinned=True)
    log_path = raw.get("log_path") or ""
    pre_head = _read_pre_apply_head(sr, raw)
    err_detail = f"detached self-apply exited without writing a result (pid {pid}, log: {log_path})"
    synthesized = _attach_post_merge_sha(
        {"ok": False, "code": "apply_error", "detail": err_detail},
        raw.get("repo"),
        pre_head,
        merge_target_path=raw.get("merge_target_path"),
    )
    _clear_active_self_apply(sr, raw)
    return None, {
        "run_id": raw.get("run_id"),
        "repo": raw.get("repo"),
        "branch": raw.get("branch"),
        "result": synthesized,
    }


def _poll_self_apply_all(
    sr: Path, now: dt.datetime | None = None, *, reader: Any = None
) -> tuple[list[dict], list[dict]]:
    """Poll all active detached self-apply slots (plus legacy single file if present)."""
    active_views: list[dict] = []
    reaped: list[dict] = []
    for raw in _read_active_self_apply_all_raw(sr):
        view, done = _poll_one_self_apply(sr, raw, now=now, reader=reader)
        if view is not None:
            active_views.append(view)
        if done is not None:
            reaped.append(done)
    return active_views, reaped


def _poll_self_apply(sr: Path, now: dt.datetime | None = None, *, reader: Any = None) -> tuple[dict | None, dict | None]:
    """Backward-compatible single-slot wrapper around `_poll_self_apply_all`."""
    active_views, reaped = _poll_self_apply_all(sr, now=now, reader=reader)
    return (active_views[0] if active_views else None, reaped[0] if reaped else None)


def _launch_self_apply_async(
    sr: Path,
    run_id: str,
    repo: str,
    branch: str,
    *,
    repo_name: str | None = None,
    work_item_ref: str | None = None,
    now: dt.datetime | None = None,
    origin: str = "accepted",
    reader: Any = None,
    cfg: dict | None = None,
) -> dict:
    """Spawn a detached self-apply maintenance worker and record its slot file under `active-self-apply/`."""
    if ap_dir(sr).is_symlink():
        raise OSError(f"refusing symlinked autopilot dir: {ap_dir(sr)}")
    raw_slot_dir = active_self_apply_dir(sr)
    if raw_slot_dir.is_symlink():
        raise OSError(f"refusing symlinked active self-apply dir: {raw_slot_dir}")
    slot_dir = _private_dir(raw_slot_dir)
    if slot_dir.is_symlink():
        raise OSError(f"refusing symlinked active self-apply dir: {slot_dir}")
    state_path = active_self_apply_slot_path(sr, run_id)
    if state_path.is_symlink():
        raise OSError(f"refusing symlinked active self-apply state file: {state_path}")
    legacy_path = active_self_apply_path(sr)
    if legacy_path.is_symlink():
        raise OSError(f"refusing symlinked legacy active self-apply state file: {legacy_path}")
    if cfg is None:
        try:
            cfg = autopilot_config.load(sr)
        except autopilot_config.AutopilotConfigError:
            cfg = autopilot_config.DEFAULTS
    sa_cfg = (cfg or {}).get("self_apply") or {}
    max_parallel = int(sa_cfg.get("max_parallel") or 3)
    use_pueue = bool(sa_cfg.get("use_pueue", False))
    qos = bool(sa_cfg.get("qos", False))

    started_at = _iso(now or _utcnow())
    base_head = _read_repo_main_head(repo)
    slug = _slug(run_id)
    raw_logs = ap_dir(sr) / "logs"
    if raw_logs.is_symlink():
        raise OSError(f"refusing symlinked logs dir: {raw_logs}")
    logs = _private_dir(raw_logs)
    raw_maint = ap_dir(sr) / "maintenance"
    if raw_maint.is_symlink():
        raise OSError(f"refusing symlinked maintenance dir: {raw_maint}")
    maint_dir = _private_dir(raw_maint)
    log_path = logs / f"self-apply-{slug}.log"
    spec_path = maint_dir / f"self-apply-{slug}.spec.json"
    staging_path = maint_dir / f"self-apply-{slug}.staging.json"
    result_path = maint_dir / f"self-apply-{slug}.result.json"
    pre_head_path = maint_dir / f"self-apply-{slug}.pre-head"
    merge_target_path = maint_dir / f"self-apply-{slug}.merge-target"
    for stale in (staging_path, result_path, pre_head_path, merge_target_path):
        try:
            if stale.exists() and not stale.is_symlink():
                stale.unlink(missing_ok=True)
        except OSError:
            pass
    import self_apply as self_apply_mod
    check_timeout = self_apply_mod.CHECK_TIMEOUT
    try:
        resolved = self_apply_mod._resolve_check_timeout(
            Path(repo),
            state_root=sr,
            repo_name=repo_name or None,
        )
        if isinstance(resolved, int) and not isinstance(resolved, bool) and resolved > 0:
            check_timeout = resolved
    except Exception:  # noqa: BLE001
        pass
    outer_timeout = max(SELF_APPLY_TIMEOUT, check_timeout * 2 + 1800)

    spec = {
        "run_id": run_id,
        "repo": repo,
        "repo_name": repo_name,
        "work_item_ref": work_item_ref,
        "branch": branch,
        "origin": origin,
        "base_head": base_head,
        "pre_head_path": str(pre_head_path),
        "merge_target_path": str(merge_target_path),
        "state_root": str(sr),
        "log_path": str(log_path),
        "staging_path": str(staging_path),
        "result_path": str(result_path),
        "group": SELF_APPLY_GROUP,
        "timeout": outer_timeout,
        "max_parallel": max_parallel,
        "use_pueue": use_pueue,
        "qos": qos,
    }
    _write_private_nofollow(spec_path, json.dumps(spec, ensure_ascii=False))
    raw_cmd = [sys.executable, "-B", str(HERE / "autopilot.py"), "--self-apply-worker", str(spec_path)]
    cmd = _wrap_background_cmd(raw_cmd, pinned=True) if qos else raw_cmd
    env = {**os.environ, "LOOME_STATE_ROOT": str(sr), "PYTHONDONTWRITEBYTECODE": "1"}
    if not env.get("LOOME_TEST_JOBS", "").strip():
        env["LOOME_TEST_JOBS"] = _self_apply_jobs_count(max_parallel)
    log_fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(log_fd, "ab") as log_fh:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            start_new_session=True,
            env=env,
        )
    pid_started_at = liveness.process_started_at(proc.pid)
    recorded_boot = liveness.boot_time(reader)
    raw = {
        "kind": "self-apply",
        "run_id": run_id,
        "repo": repo,
        "repo_name": repo_name,
        "branch": branch,
        "origin": origin,
        "base_head": base_head,
        "pre_head_path": str(pre_head_path),
        "merge_target_path": str(merge_target_path),
        "pid": proc.pid,
        "pgid": proc.pid,
        "pid_started_at": pid_started_at,
        "boot_time": recorded_boot,
        "started_at": started_at,
        "log_path": str(log_path),
        "staging_path": str(staging_path),
        "result_path": str(result_path),
        "spec_path": str(spec_path),
        "state_path": str(state_path),
    }
    try:
        _write_private_nofollow(state_path, json.dumps(raw, ensure_ascii=False))
    except BaseException:
        _terminate_pgid(proc.pid, grace_s=1.0, pinned=True)
        try:
            proc.wait(timeout=1.0)
        except (subprocess.TimeoutExpired, OSError):
            pass
        raise
    _log(sr, "self_apply_launched", run_id=run_id, branch=branch, pid=proc.pid, log_path=str(log_path))
    return _maintenance_view(raw, now=now, reader=reader, liveness_state="live") or raw


def _run_self_apply_exec(spec_path: str) -> int:
    """Execute `self_apply.apply(..., merge_lock_path=...)` and write `staging_path`.

    Stage A (worktree, rebase, check.sh, review_gate) runs unlocked so parallel slots run
    concurrently; Stage B acquires `self-apply.lock` only for final reconciliation, merge, push,
    reinstall, and sync.
    """
    sp = Path(spec_path)
    spec = json.loads(sp.read_text(encoding="utf-8"))
    out_path = Path(spec.get("staging_path") or spec["result_path"])
    sr = Path(spec["state_root"])
    lock_path = _self_apply_lock_path(sr)
    _private_dir(lock_path.parent)
    import self_apply as self_apply_mod
    pre_apply_head = _read_repo_main_head(spec.get("repo"))
    pre_head_str = spec.get("pre_head_path")
    if pre_apply_head and isinstance(pre_head_str, str) and pre_head_str:
        try:
            _write_private_nofollow(Path(pre_head_str), pre_apply_head)
        except OSError:
            pass
    try:
        policy = self_apply_mod.auto_accept_policy(spec["repo"], name=spec.get("repo_name"))
        if not policy.get("enabled"):
            out = {
                "ok": False,
                "code": "auto_accept_disabled",
                "detail": f"auto_accept is disabled for {spec['repo']}",
            }
        else:
            mt_str = spec.get("merge_target_path")
            apply_kwargs: dict[str, Any] = {
                "origin": spec.get("origin") or "accepted",
                "merge_lock_path": lock_path,
                "state_root": sr,
                "repo_name": spec.get("repo_name"),
                "work_item_ref": spec.get("work_item_ref"),
            }
            if isinstance(mt_str, str) and mt_str:
                apply_kwargs["merge_target_path"] = Path(mt_str)
            out = self_apply_mod.apply(spec["repo"], spec["branch"], **apply_kwargs)
    except Exception as exc:  # noqa: BLE001
        out = _attach_post_merge_sha(
            {"ok": False, "code": "apply_error", "detail": f"{type(exc).__name__}: {exc}"},
            spec.get("repo"),
            pre_apply_head or spec.get("base_head"),
            merge_target_path=spec.get("merge_target_path"),
        )
    else:
        if not isinstance(out, dict):
            out = _attach_post_merge_sha(
                {"ok": False, "code": "apply_error", "detail": f"unexpected self_apply result: {type(out).__name__}"},
                spec.get("repo"),
                pre_apply_head or spec.get("base_head"),
                merge_target_path=spec.get("merge_target_path"),
            )
    _write_private_nofollow(out_path, json.dumps(out, ensure_ascii=False))
    return 0 if out.get("ok") else 1


def _run_self_apply_direct_fallback(
    cmd: list[str],
    *,
    timeout: int,
    env: dict[str, str],
    lock_path: Path,
    qos: bool = False,
) -> subprocess.CompletedProcess:
    """Direct isolated-session execution with pgid cleanup.

    Stage B mutual exclusion is enforced inside `self_apply.apply(..., merge_lock_path=lock_path)`.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="loome-self-apply-exec-") as td:
        out_path = Path(td) / "stdout.txt"
        err_path = Path(td) / "stderr.txt"
        proc = None
        timed_out = False
        interrupted_sig: int | None = None
        prev_handlers: dict[int, Any] = {}
        rc = 1

        def _on_signal(signum: int, _frame: Any) -> None:
            nonlocal interrupted_sig
            interrupted_sig = signum
            if proc is not None and _is_valid_pid(proc.pid):
                _terminate_pgid(proc.pid, grace_s=2.0, pinned=True)
            raise InterruptedError(f"interrupted by signal {signum}")

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):
                pass
        launch_cmd = _wrap_background_cmd(cmd, pinned=True) if qos else cmd
        with open(out_path, "wb") as out_fh, open(err_path, "wb") as err_fh:
            try:
                proc = subprocess.Popen(
                    launch_cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=out_fh,
                    stderr=err_fh,
                    env=env,
                    start_new_session=True,
                )
                rc = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                rc = 124
            except InterruptedError:
                rc = 128 + (interrupted_sig or signal.SIGTERM)
            except (OSError, subprocess.SubprocessError) as exc:
                err_fh.write(f"{type(exc).__name__}: {exc}\n".encode("utf-8", errors="replace"))
                rc = 1
            finally:
                for sig, handler in prev_handlers.items():
                    try:
                        signal.signal(sig, handler)
                    except (ValueError, OSError):
                        pass
                if proc is not None and _is_valid_pid(proc.pid):
                    _terminate_pgid(proc.pid, grace_s=2.0, pinned=True)
                    try:
                        proc.wait(timeout=1.0)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
        stdout = out_path.read_text(encoding="utf-8", errors="replace") if out_path.is_file() else ""
        stderr = err_path.read_text(encoding="utf-8", errors="replace") if err_path.is_file() else ""
        if interrupted_sig is not None:
            suffix = f"Interrupted by signal {interrupted_sig}"
            stderr = f"{stderr}\n{suffix}" if stderr else suffix
        elif timed_out:
            suffix = f"TimeoutExpired: timed out after {timeout}s"
            stderr = f"{stderr}\n{suffix}" if stderr else suffix
        return subprocess.CompletedProcess(cmd, rc, stdout, stderr)


def _run_self_apply_worker(spec_path: str) -> int:
    """Detached worker: run `--self-apply-exec` directly (default) or via queue adapter when
    `use_pueue=True`, guarantee `result_path` is written on timeout/error (preserving `sha` if
    `main` moved), and wake the autopilot tick."""
    sp = Path(spec_path)
    spec = json.loads(sp.read_text(encoding="utf-8"))
    result_path = Path(spec["result_path"])
    sr = Path(spec["state_root"])
    exec_cmd = [sys.executable, "-B", str(HERE / "autopilot.py"), "--self-apply-exec", str(sp)]
    max_parallel = int(spec.get("max_parallel") or 3)
    use_pueue = bool(spec.get("use_pueue", False))
    qos = bool(spec.get("qos", False))
    env = {**os.environ, "LOOME_STATE_ROOT": str(sr), "PYTHONDONTWRITEBYTECODE": "1"}
    if not env.get("LOOME_TEST_JOBS", "").strip():
        env["LOOME_TEST_JOBS"] = _self_apply_jobs_count(max_parallel)
    timeout = int(spec.get("timeout") or SELF_APPLY_TIMEOUT)
    group = str(spec.get("group") or SELF_APPLY_GROUP)
    label = f"self-apply:{spec.get('branch') or spec.get('run_id') or 'job'}"
    lock_path = _self_apply_lock_path(sr)
    # Pin strictly to LOOME_ROOT/adapters so env vars cannot redirect self-apply's queue adapter.
    adapter = _exec_queue_adapter(pinned=True) if use_pueue else None
    run_ser = getattr(adapter, "run_serialized", None) if adapter is not None else None
    proc: subprocess.CompletedProcess
    try:
        if use_pueue and callable(run_ser):
            proc = run_ser(
                exec_cmd,
                timeout=timeout,
                env=env,
                group=group,
                label=label,
                qos=qos,
                lock_path=None,
            )
        else:
            proc = _run_self_apply_direct_fallback(
                exec_cmd,
                timeout=timeout,
                env=env,
                lock_path=lock_path,
                qos=qos,
            )
    except Exception as exc:  # noqa: BLE001
        proc = subprocess.CompletedProcess(exec_cmd, 1, "", f"{type(exc).__name__}: {exc}")
    if proc.stdout:
        sys.stdout.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    staging_str = spec.get("staging_path")
    staging_path = Path(staging_str) if isinstance(staging_str, str) and staging_str else None
    if staging_path is not None and staging_path != result_path and staging_path.is_file() and not staging_path.is_symlink():
        if result_path.is_symlink():
            raise OSError(f"refusing to overwrite symlink {result_path}")
        os.replace(staging_path, result_path)
    if not result_path.is_file():
        tail = " | ".join(((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()[-5:])
        fallback = _attach_post_merge_sha(
            {
                "ok": False,
                "code": "apply_error",
                "detail": f"self-apply worker exited {proc.returncode} without writing result" + (f": {tail}" if tail else ""),
            },
            spec.get("repo"),
            _read_pre_apply_head(sr, spec),
            merge_target_path=spec.get("merge_target_path"),
        )
        _write_private_nofollow(result_path, json.dumps(fallback, ensure_ascii=False))
    wake.drop(sr, f"self-apply-{_slug(str(spec.get('run_id') or 'job'))}")
    return proc.returncode


# -- row helpers ----------------------------------------------------------------------------


def _sa(row: dict) -> dict:
    sa = row.get("start_args")
    return dict(sa) if isinstance(sa, dict) else {}


def _ap(sa: dict) -> dict:
    ap = sa.get("autopilot")
    sa["autopilot"] = ap if isinstance(ap, dict) else {}
    return sa["autopilot"]


def _rows(store: RunStore, status: str) -> list[dict]:
    """The tick manages development and timer runs. Chat rows belong to the bot."""
    rows = store.list_runs(status=status, kind="background", limit=BIG)
    rows.extend(store.list_runs(status=status, kind="scheduled", limit=BIG))
    return sorted(rows, key=lambda r: (r.get("created_at") or "", r["run_id"]))


def _target_rows(store: RunStore, status: str, run_ids: list[str] | set[str] | None = None) -> list[dict]:
    """Return runs in `status`, using direct primary-key lookups when keyed `run_ids` are supplied."""
    if not run_ids:
        return _rows(store, status)
    out: list[dict] = []
    seen: set[str] = set()
    for rid in run_ids:
        if rid in seen:
            continue
        seen.add(rid)
        row = store.get_run(rid)
        if row is not None and row.get("kind") in ("background", "scheduled") and row.get("status") == status:
            out.append(row)
    return sorted(out, key=lambda r: (r.get("created_at") or "", r["run_id"]))


def _slot_kind(row: dict) -> str:
    return row.get("kind") or "background"


def _item_origin(run_id: str, mode: str = "question") -> dict:
    return {"kind": "run", "mode": mode, "run_id": run_id, "purpose": NOTICE}


# -- HITL items opened by the tick -----------------------------------------------------------


def _collect_h4_git_stats(
    targets: list[dict],
    *,
    default_branch: str | None = None,
    default_base: str | None = None,
) -> list[dict[str, Any]]:
    """Collect structured per-repo git diff stats from target repo refs so H4 never depends on live worktrees."""
    out: list[dict[str, Any]] = []
    for t in targets:
        if not isinstance(t, dict):
            continue
        repo_p = t.get("repo")
        branch = t.get("branch") or default_branch
        if not (repo_p and branch):
            continue
        tip = _branch_head_sha(repo_p, branch)
        if not tip:
            continue
        base_ref = t.get("base") or default_base
        files_changed = 0
        insertions = 0
        deletions = 0
        commits_ahead: int | None = None
        if isinstance(base_ref, str) and base_ref.strip() and not base_ref.strip().startswith("-"):
            base_s = base_ref.strip()
            numstat = _git(repo_p, "diff", "--numstat", f"{base_s}..{tip}", "--", timeout=15)
            if numstat is not None and numstat.returncode == 0:
                for ln in numstat.stdout.splitlines():
                    parts = ln.split("\t")
                    if len(parts) < 3:
                        continue
                    files_changed += 1
                    if parts[0].isdigit():
                        insertions += int(parts[0])
                    if parts[1].isdigit():
                        deletions += int(parts[1])
            ahead_res = _git(repo_p, "rev-list", "--count", f"{base_s}..{tip}", "--", timeout=15)
            if ahead_res is not None and ahead_res.returncode == 0 and ahead_res.stdout.strip().isdigit():
                commits_ahead = int(ahead_res.stdout.strip())
        entry: dict[str, Any] = {
            "repo": str(t.get("name") or Path(str(repo_p)).name or repo_p),
            "branch": str(branch),
            "commit": tip,
            "files_changed": files_changed,
            "insertions": insertions,
            "deletions": deletions,
        }
        if isinstance(base_ref, str) and base_ref.strip():
            entry["base_ref"] = base_ref.strip()
        if commits_ahead is not None:
            entry["commits_ahead"] = commits_ahead
        out.append(entry)
    return out


class _Items:
    """Opens HITL items and hands them to `hitl.notify` (queued; `hitl.flush` sends them together), unless `notify=False` is passed to record a silent local item."""

    def __init__(self, sr: Path, ctx: dict, now: dt.datetime, intake_label: Callable[[str], str | None] | None = None):
        self.sr, self.ctx, self.now = sr, ctx, now
        self.intake_label = intake_label
        self.opened: list[dict] = []

    def ref(self, row: dict) -> str:
        """How a run is named in a title: its work item's number (else alias), else the run id.

        `work_item_ref` is the internal record id, which `hitl.redact` masks as a long secret, so it is
        never shown; a failed lookup falls back to the run id."""
        item_id = row.get("work_item_ref")
        if item_id and self.intake_label is not None:
            try:
                label = self.intake_label(item_id)
            except Exception as exc:  # noqa: BLE001 - a naming problem never stops the tick
                _log(self.sr, "label_failed", item=item_id, error=f"{type(exc).__name__}: {exc}")
                label = None
            if label:
                return label
        return row["run_id"]

    def _notify_and_track(self, item: dict, *, notify: bool = True, gate: str | None = None,
                          run_id: str | None = None) -> dict:
        if notify:
            try:
                hitl.notify(self.sr, item["id"], **self.ctx)
            except Exception as exc:  # noqa: BLE001 - an outlet problem never stops the tick
                _log(self.sr, "notify_failed", item=item["id"], error=f"{type(exc).__name__}: {exc}")
        self.opened.append({"id": item["id"], "gate": gate, "run_id": run_id})
        return item

    def ask_human(self, *, notify: bool = True, **kw: Any) -> dict:
        item = hitl.ask_human(self.sr, now=self.now, **kw)
        return self._notify_and_track(item, notify=notify, gate=kw.get("gate"),
                                      run_id=kw.get("run_id") or (kw.get("origin") or {}).get("run_id"))

    def request_hard_gate(self, *, notify: bool = True, **kw: Any) -> dict:
        item = hitl.request_hard_gate(self.sr, now=self.now, **kw)
        return self._notify_and_track(item, notify=notify, gate=kw.get("gate"),
                                      run_id=kw.get("run_id") or (kw.get("origin") or {}).get("run_id"))

    def request_acceptance(self, *, notify: bool = True, **kw: Any) -> dict:
        item = hitl.request_acceptance(self.sr, now=self.now, **kw)
        return self._notify_and_track(item, notify=notify, gate=kw.get("gate"),
                                      run_id=kw.get("run_id") or (kw.get("origin") or {}).get("run_id"))

    def post_notice(self, *, notify: bool = True, **kw: Any) -> dict:
        item = hitl.post_notice(self.sr, now=self.now, **kw)
        return self._notify_and_track(item, notify=notify, gate=kw.get("gate"),
                                      run_id=kw.get("run_id") or (kw.get("origin") or {}).get("run_id"))

    def open_telemetry_proposal(self, **kw: Any) -> dict:
        orig = kw.get("origin") or {}
        wi_ref = str(orig.get("ref") or "telemetry")
        run_ref = str(orig.get("cluster_key") or orig.get("ref") or "telemetry")
        clean_kw = {k: v for k, v in kw.items() if k not in ("admission_class", "human_review_required")}
        return self.request_acceptance(
            work_item_id=wi_ref,
            run_id=run_ref,
            gate="telemetry_proposal",
            **clean_kw,
        )

    def h6(self, row: dict, code: str) -> dict:
        """The question for a manual run: what the run says is wrong and what it asks first, the mechanics
        last (D-45bb8c5c). `answer and continue` is offered when the run said something to reply to and can be
        resumed. An
        item run's folder is only removed on `save and remove`, which saves its work first (D-0795a2fe). A
        repro run's folder is removed after the run whatever is answered (`_repro_finished`), so that one
        keeps the single "keep waiting" choice."""
        ref = self.ref(row)
        outcome = _outcome(self.sr, row)
        undelivered = _has_undelivered_answer(self.sr, row, outcome)
        title = f"Run {ref} needs a person ({code})"
        head = (f"Run {row['run_id']} is `manual`: {code}. It will not be resumed automatically. "
                f"Worktree: {row.get('worktree') or '-'}; branch: {row.get('branch') or '-'}.")
        choices, recommended = ["keep waiting"], "keep waiting"
        if not _ap(_sa(row)).get("repro"):
            if row.get("kind") == "scheduled":
                head += " This job uses a project directory. It stays in place."
                choices, recommended = [KEEP_FOLDER], KEEP_FOLDER
            elif _is_plain_workspace(row, _ap(_sa(row))):
                head += " This run uses a plain workspace directory (no git repository); it stays in place."
                choices, recommended = [KEEP_FOLDER], KEEP_FOLDER
            else:
                report = _work_report(row, _ap(_sa(row)))
                state = ("unknown (the folder could not be read)" if report is None else
                         f"{report['commits']} commit(s) not in the repository, {report['files']} uncommitted or "
                         "untracked file(s)")
                ignored = f" Ignored top-level paths: {', '.join(report['ignored'])}." if report and report["ignored"] else ""
                head += (f" Unsaved work in the folder: {state}. `{SAVE_AND_REMOVE}` stores them under a private ref in "
                         "the repository (nothing is pushed), checks the copy, then removes the folder; if that fails "
                         f"the folder stays. `{KEEP_FOLDER}` removes nothing. Ignored files are never saved. Also not saved: earlier staged "
                         f"versions of files changed again, commits no branch or tag points to, and submodule contents.{ignored}")
                choices, recommended = [SAVE_AND_REMOVE, KEEP_FOLDER], SAVE_AND_REMOVE
                if code == "branch_exists" and report is not None and report.get("commits", 0) > 0:
                    head += (f" `{RESOLVE_AND_MERGE}` fetches the repository's existing branch into the worktree as "
                             f"`{EXISTING_BRANCH_REF}` and resumes the run to reconcile and keep the superset, then "
                             "proceeds into verification and acceptance/`self-apply` (the existing branch is backed up under a private ref before updating).")
                    choices, recommended = [RESOLVE_AND_MERGE, KEEP_FOLDER, SAVE_AND_REMOVE], RESOLVE_AND_MERGE
            if undelivered:
                outcome = {**outcome, "needs": []}  # answered already
            elif (run_outcome.asks(outcome) or outcome["message"]) and _session(row) and _head_code(row) is None:
                choices = [run_outcome.ANSWER_AND_CONTINUE, *choices]
                if run_outcome.asks(outcome):
                    recommended = run_outcome.ANSWER_AND_CONTINUE
                if outcome["needs"] and code in run_outcome.ASKING:
                    title = f"Run {ref} waits for your answer: {len(outcome['needs'])} question(s)"
                head += (f" `{run_outcome.ANSWER_AND_CONTINUE}` sends your answer to the run, which goes on in the "
                         "same folder; nothing is removed.")
        h6_needs = list(outcome.get("needs") or []) if isinstance(outcome, dict) else []
        is_hard_gate = code in failure_triage.HARD_GATE_ERROR_CODES
        wi_ref = str(row.get("work_item_ref") or row["run_id"])
        bhead = _branch_head_sha(_ap(_sa(row)).get("repo"), row.get("branch"))
        ops_h6_codes = (
            structured_hitl.OPS_ERROR_CODES
            | _PREP_TRANSIENT_INTERNAL_CODES
            | frozenset({
                "runner", "timeout", "start_usage", "prep_record_failed",
                "missing_summary", "malformed_json", "empty_response", "not_reproduced",
                "quota_attempts", "resume_attempts", "head_unreadable",
            })
        )
        has_blocked_or_msg = isinstance(outcome, dict) and (
            outcome.get("outcome") == "blocked" or bool(str(outcome.get("message") or "").strip())
        )
        has_branch_exists_commits = bool(
            code == "branch_exists"
            and RESOLVE_AND_MERGE in choices
        )
        h6_payload = {
            "kind": "h6_run_question",
            "subtype": "manual_run",
            "run_id": row["run_id"],
            "work_item_ref": ref,
            "code": code,
            "branch": row.get("branch") or "",
            "worktree": row.get("worktree") or "",
            "undelivered_answer": bool(undelivered),
            "choice_effects": {
                k: v for k, v in {
                    "answer and continue": {"label": "回答并继续", "effect": "把你的回答交给 run，它在原来的目录里接着做。", "reversible": True, "next": "下一次 tick 继续执行"},
                    "keep waiting": {"label": "知道了，先留着", "effect": "只关闭这个问题，保留目录和改动，run 不会自动恢复。", "reversible": True, "next": "无"},
                    KEEP_FOLDER: {"label": "保留目录", "effect": "关闭这个问题，保留 run 的目录和改动。", "reversible": True, "next": "无"},
                    SAVE_AND_REMOVE: {"label": "保存后删除目录", "effect": "先将改动保存至本机 refs/loome/saved，核对无误后删除目录。", "reversible": True, "next": "下一次 tick 保存并删除目录"},
                }.items() if k in choices
            },
        }
        if is_hard_gate:
            return self.request_hard_gate(
                work_item_id=wi_ref,
                gate="H6",
                hitl_type="permission_admin",
                title=title,
                body=run_outcome.body(outcome, code, head, undelivered),
                choices=choices,
                recommended=recommended,
                urgency="normal",
                origin=_item_origin(row["run_id"]),
                outcome=outcome,
                payload=h6_payload,
                run_id=row["run_id"],
                branch_head=bhead,
                error_code=code,
            )
        if h6_needs:
            return self.ask_human(
                work_item_id=wi_ref,
                questions=h6_needs,
                hitl_type="permission_admin",
                title=title,
                body=run_outcome.body(outcome, code, head, undelivered),
                choices=choices,
                recommended=recommended,
                urgency="normal",
                origin=_item_origin(row["run_id"]),
                gate="H6",
                outcome=outcome,
                payload=h6_payload,
                run_id=row["run_id"],
                branch_head=bhead,
            )
        if code in ops_h6_codes and not has_blocked_or_msg and not has_branch_exists_commits:
            ops_detail = run_outcome.body(outcome, code, head, undelivered) or (
                f"Run {row['run_id']} stopped ({code}). Worktree: {row.get('worktree') or '-'}; "
                f"branch: {row.get('branch') or '-'}."
            )
            return hitl.record_ops_recovery(
                self.sr,
                code=code or "manual_h6",
                title=title,
                detail=ops_detail,
                source="autopilot:h6",
                action="retry",
                work_item_id=wi_ref,
                run_id=row["run_id"],
                branch_head=bhead,
                now=self.now,
            )
        q_text = (
            (str(outcome.get("message") or "").strip() if has_blocked_or_msg else "")
            or f"Run {ref} stopped ({code}): choose action ({', '.join(choices)})"
        )
        return self.ask_human(
            work_item_id=wi_ref,
            questions=[{"question": q_text}],
            hitl_type="permission_admin",
            title=title,
            body=run_outcome.body(outcome, code, head, undelivered),
            choices=choices,
            recommended=recommended,
            urgency="normal",
            origin=_item_origin(row["run_id"]),
            gate="H6",
            outcome=outcome,
            payload=h6_payload,
            run_id=row["run_id"],
            branch_head=bhead,
        )

    def h4(self, row: dict, repo: str | None, base: str | None, applied: dict | None = None,
           folder: str | None = None, accepted: dict | None = None, outcome: dict | None = None,
           *, changed: list[dict] | None = None, plain_workspace: bool = False,
           auto_continue_stopped: str | None = None, auto_continue_attempts: int = 0,
           auto_accept: dict | None = None, human_review_required: bool = False,
           review_info: dict | None = None) -> dict:
        """`outcome`: what the run says it did, shown first. `applied`: the failed self-apply result of a loome
        branch (`self_apply.apply`), `accepted`: the acceptance/pre-review result of another one (`acceptance.for_tick`);
        either is said in the body.
        `folder`: what became of the run directory when it was not simply removed (its work saved, or kept)."""
        ref = self.ref(row)
        gone = folder or "the run directory was removed."
        if accepted is not None and accepted.get("pre_review"):
            if accepted.get("ok") is True:
                state = (f"Pre-review passed (clean): {accepted.get('review') or '-'}; waiting for human acceptance; "
                         f"nothing was pushed, merged or deployed; {gone}")
            else:
                state = (f"Pre-review did not pass: {accepted.get('code')} ({accepted.get('detail') or '-'}); "
                         f"waiting for human acceptance; nothing was pushed, merged or deployed; {gone}")
        elif accepted is not None:
            state = (f"loome did not accept it: {accepted.get('code')} ({accepted.get('detail') or '-'}); "
                     f"nothing was pushed, merged or deployed; {gone}")
        elif applied is None:
            if plain_workspace:
                state = f"Nothing was pushed, merged or deployed; {gone}"
            else:
                state = f"It has commits and nothing was pushed, merged or deployed; {gone}"
        elif applied.get("sha"):
            state = (f"It was merged to main as {applied['sha']}, but applying it stopped: {applied.get('code')}"
                     f" ({applied.get('detail') or '-'}). Finish or undo that step by hand."
                     + (f" Safety-relevant paths changed: {', '.join(applied['safety_paths'])}."
                        if applied.get("safety_paths") else "")
                     + (f" {folder[0].upper()}{folder[1:]}" if folder else ""))
        else:
            state = (f"It was not applied automatically: {applied.get('code')} ({applied.get('detail') or '-'}); "
                     f"nothing was pushed, merged or deployed; {gone}")
        stopped = auto_continue_stopped or _ap(_sa(row)).get("auto_continue_stopped")
        attempts = auto_continue_attempts or int(_ap(_sa(row)).get("auto_continue_attempts") or 0)
        if stopped == "max_attempts":
            state += f" Auto-continue stopped after {attempts} attempt(s)."
        elif stopped == "loop_detected":
            state += " Auto-continue stopped because the same state repeated with no new progress."
        aa_ap = auto_accept if isinstance(auto_accept, dict) else (_ap(_sa(row)).get("auto_accept") or {})
        aa_reason = aa_ap.get("escalated_reason") if isinstance(aa_ap, dict) else None
        if aa_reason:
            aa_counts = (
                f"continue={int(aa_ap.get('continue_attempts') or 0)}, "
                f"rebase={int(aa_ap.get('rebase_attempts') or 0)}, "
                f"fetch={int(aa_ap.get('fetch_attempts') or 0)}"
            )
            state += f" Auto-accept escalated ({aa_reason}; {aa_counts})."
        if plain_workspace:
            details = f"Run {row['run_id']} finished in plain workspace {row.get('worktree') or '-'} (no git repository). "
        elif changed and len(changed) > 1:
            desc = ", ".join(
                f"{e['repo']} (branch {e.get('branch') or row.get('branch') or '-'}, base {e.get('base') or '-'})"
                for e in changed
            )
            details = f"Run {row['run_id']} finished: branches in {desc}. "
        else:
            details = f"Run {row['run_id']} finished: branch {row.get('branch') or '-'} in {repo}, base {base}. "
        h4_origin = _item_origin(row["run_id"])
        fail_obj = (
            applied if (applied is not None and not applied.get("ok"))
            else (accepted if (accepted is not None and not accepted.get("ok")) else None)
        )
        if fail_obj is not None:
            if fail_obj.get("code"):
                h4_origin["failure_code"] = str(fail_obj["code"])
            if fail_obj.get("sha"):
                h4_origin["post_merge_sha"] = str(fail_obj["sha"])
        is_hard_gate = bool(
            (applied is not None and (applied.get("sha") or applied.get("code") in failure_triage.HARD_GATE_ERROR_CODES))
            or (accepted is not None and accepted.get("code") in failure_triage.HARD_GATE_ERROR_CODES)
        )
        h4_targets = (
            list(changed)
            if changed
            else ([{"repo": repo, "branch": row.get("branch"), "base": base}] if repo else [])
        )
        fail_code = str(fail_obj["code"]).strip() if (fail_obj is not None and fail_obj.get("code")) else None
        wi_ref = str(row.get("work_item_ref") or row["run_id"])
        bhead = _branch_heads_binding(h4_targets)
        rev_status = str(review_info["review_status"]) if isinstance(review_info, dict) and review_info.get("review_status") else None
        fail_is_review = bool(
            fail_code and (
                fail_code.startswith("review_")
                or fail_code in ("must_fix", "malformed", "empty", "quota", "timeout", "unavailable")
            )
        )
        rev_path = (
            (str(review_info["review_path"]) if isinstance(review_info, dict) and review_info.get("review_path") else None)
            or (str(fail_obj["review"]) if isinstance(fail_obj, dict) and fail_obj.get("review") else None)
            or (str(accepted["review"]) if isinstance(accepted, dict) and accepted.get("review") else None)
            or (
                _ap(_sa(row)).get("review")
                if (fail_obj is None or fail_is_review) and isinstance(_ap(_sa(row)).get("review"), str)
                else None
            )
        )
        body_text = run_outcome.body(outcome or _outcome(self.sr, row), None, details + state)
        h4_structured: dict[str, Any] = {}
        if fail_obj is not None:
            h4_structured["apply_status"] = {
                "code": fail_code or "",
                "detail": str(fail_obj.get("detail") or ""),
                "safety_paths": bool(fail_obj.get("safety_paths") or fail_code == "safety_path_requires_human"),
                "not_applied": not bool(fail_obj.get("sha")),
                "review_must_fix": fail_code == "review_must_fix",
            }
        rev_code = (
            fail_code
            if fail_is_review
            else (
                rev_status
                or ("clean" if (isinstance(accepted, dict) and accepted.get("pre_review") and accepted.get("ok") is True) else None)
            )
        )
        mf_items = read_review_must_fix_items(self.sr, rev_path) if isinstance(rev_path, str) and rev_path else []
        if rev_code or mf_items:
            mf_summary = [
                (f"{m['location']}: {m['issue']}" if m.get("location") else m.get("issue", ""))
                for m in mf_items[:3]
                if m.get("location") or m.get("issue")
            ]
            h4_structured["review"] = {
                **({"code": str(rev_code)} if rev_code else {}),
                "must_fix_count": len(mf_items),
                "must_fix_summary": mf_summary,
                **({"detail": str(fail_obj.get("detail") or "")} if fail_is_review and isinstance(fail_obj, dict) and fail_obj.get("detail") else {}),
            }
        if not plain_workspace and h4_targets:
            h4_git_stats = _collect_h4_git_stats(
                h4_targets, default_branch=row.get("branch"), default_base=base,
            )
            if h4_git_stats:
                h4_structured["git_stats"] = h4_git_stats
        h4_payload = {
            "kind": "h4_branch_ready",
            "run_id": row["run_id"],
            "work_item_ref": ref,
            "repo": repo or "",
            "branch": row.get("branch") or "",
            "base": base or "",
            "targets": [
                {"repo": str(e.get("repo") or ""), "branch": str(e.get("branch") or row.get("branch") or ""), "base": str(e.get("base") or "")}
                for e in h4_targets[:20] if isinstance(e, dict)
            ],
            "plain_workspace": bool(plain_workspace),
            "folder_state": gone,
            "failure_code": fail_code or "",
            "failure_detail": str(fail_obj.get("detail") or "") if fail_obj is not None else "",
            "post_merge_sha": str(applied.get("sha") or "") if (applied is not None and applied.get("sha")) else "",
            "safety_paths": [str(p) for p in (applied.get("safety_paths") or [])[:20]] if applied is not None else [],
            "auto_continue_stopped": stopped or "",
            "auto_continue_attempts": attempts,
            "choice_effects": {
                "accept": {"label": "接受", "effect": "只关闭这个问题并记下「接受」，不会自动合并、推送或部署分支。", "reversible": True, "next": "仅写 wake 文件"},
                "rework": {"label": "返工", "effect": "autopilot 将自动重建工作目录并带着意见与评审必改项继续返工。", "reversible": True, "next": "自动拉起返工 run"},
            },
        }
        if is_hard_gate:
            return self.request_hard_gate(
                work_item_id=wi_ref,
                gate="H4",
                hitl_type="acceptance_release",
                title=f"Branch ready for {ref}",
                body=body_text,
                choices=["accept", "rework"],
                urgency="normal",
                origin=h4_origin,
                outcome=outcome,
                payload=h4_payload,
                run_id=row["run_id"],
                branch_head=bhead,
                error_code=fail_code,
                review_status=rev_status,
                review_path=rev_path,
                **h4_structured,
            )
        norm_rs = (rev_status or "").strip().lower()
        rev_cls = structured_hitl.classify_review_code(rev_status)
        is_ops_rev = (
            rev_cls == "ops_error"
            or norm_rs == "ops_error"
            or norm_rs in structured_hitl.OPS_ERROR_CODES
        )
        is_fail_rev = (
            rev_cls == "fail"
            or norm_rs == "fail"
            or norm_rs in structured_hitl.FAIL_CODES
        )
        if (fail_code and fail_code in structured_hitl.OPS_ERROR_CODES) or is_ops_rev:
            return hitl.record_ops_recovery(
                self.sr,
                code=fail_code or norm_rs or "ops_error",
                title=f"Branch ready for {ref}",
                detail=body_text,
                source="autopilot:h4",
                action="retry",
                work_item_id=wi_ref,
                run_id=row["run_id"],
                branch_head=bhead,
                now=self.now,
            )
        if fail_obj is not None or is_fail_rev:
            return self.ask_human(
                work_item_id=wi_ref,
                questions=[{"question": f"Branch {ref} ({fail_code or norm_rs or 'failed'}): accept or rework?"}],
                hitl_type="acceptance_release",
                title=f"Branch ready for {ref}",
                body=body_text,
                choices=["accept", "rework"],
                urgency="normal",
                origin=h4_origin,
                gate="H4",
                outcome=outcome,
                payload=h4_payload,
                run_id=row["run_id"],
                branch_head=bhead,
                review_status=rev_status,
                review_path=rev_path,
                **h4_structured,
            )
        return self.request_acceptance(
            work_item_id=wi_ref,
            run_id=row["run_id"],
            branch_head=bhead,
            title=f"Branch ready for {ref}",
            body=body_text,
            hitl_type="acceptance_release",
            choices=["accept", "rework"],
            urgency="normal",
            origin=h4_origin,
            gate="H4",
            outcome=outcome,
            payload=h4_payload,
            review_status=rev_status,
            review_path=rev_path,
            **h4_structured,
        )

    def gate(self, row: dict, denials: list[dict]) -> dict:
        """One hard gate per run (default "do not", no deadline) for denials that are GATE or a leftover EQ."""
        lines = []
        structured_denials: list[dict[str, Any]] = []
        for idx, d in enumerate(denials):
            parts = [f"{k.replace('_', ' ')} {d[k]}" for k in ("kind", "command_prefix", "path_class") if d.get(k)]
            lines.append(f"- {d.get('tool', '?')} (class {d['_class']}, source {d.get('source', '?')})"
                         + (f": {', '.join(parts)}" if parts else ""))
            if idx < 30:
                structured_denials.append({
                    "tool": str(d.get("tool") or "?"),
                    **({"class": str(d["_class"])} if d.get("_class") else {}),
                    **({"source": str(d["source"])} if d.get("source") else {}),
                    **{
                        k: str(d[k])
                        for k in ("kind", "command_prefix", "path_class", "path", "url", "pattern", "target", "detail")
                        if d.get(k)
                    },
                })
        ref = self.ref(row)
        return self.request_hard_gate(
            work_item_id=str(row.get("work_item_ref") or row["run_id"]),
            gate="GATE",
            hitl_type="permission_admin",
            title=f"Run {ref}: {len(denials)} denied request(s)",
            body="The host denied these requests and the run must not route around them:\n" + "\n".join(lines),
            choices=["do not"], recommended="do not", default="do not",
            urgency="normal", origin=_item_origin(row["run_id"]),
            payload={
                "kind": "hard_gate",
                "subtype": "denials",
                "run_id": row["run_id"],
                "work_item_ref": ref,
                "denial_count": len(denials),
                "denials": structured_denials,
                "choice_effects": {
                    "do not": {"label": "不要绕过", "effect": "记录「不要绕过」，保留现有限制，不授权也不重试。", "reversible": True, "next": "无"},
                },
            },
            run_id=row["run_id"], branch_head=_branch_head_sha(_ap(_sa(row)).get("repo"), row.get("branch")),
            denials=structured_denials)


GATED_KINDS = ("outside-path", "network", "push", "credential")  # structural `kind`s the owner must hear about
SHAPE_KINDS = ("heredoc", "multi")                              # shell-shape problems only: recorded, never raised


def classify_denial(d: dict) -> str:
    """EQ, SKIP, GATE or UNKNOWN from structural fields only (design section 6).

    A gated `kind` (outside-path, network, push, credential) or a user "deny" is always GATE, even
    when the adapter also named another class: a command that is both a shape problem and a gated
    effect counts as the gated one. Otherwise the adapter may name the class itself. A shape-only
    kind (heredoc, multi) is SKIP: it is recorded on the run and raises nothing. Anything else is
    UNKNOWN: it goes into the daily summary, never a silent skip. A request still denied after its
    equivalent retries (EQ) is raised as a GATE item at the end.
    """
    if d.get("kind") in GATED_KINDS or d.get("source") == "user":
        return "GATE"
    cls = d.get("class")
    if cls in ("EQ", "SKIP", "GATE"):
        return cls
    return "SKIP" if d.get("kind") in SHAPE_KINDS else "UNKNOWN"


# -- daily summary of unclassified denials ------------------------------------------------------

DENIAL_SUMMARY = "denial-summary.json"
SUMMARY_KEEP = 2000         # pending entries kept at most (the oldest go first, and the drop is logged)
SUMMARY_LINES = 30          # grouped lines shown in the notice; the rest is counted
SUMMARY_FIELDS = ("tool", "command_prefix", "path_class", "kind")
SUMMARY_HEADER = ("Denied requests that could not be classified. Each stays on its run record. To see whether "
                  "a pattern can be allowed or avoided, use the auditing-permission-prompts skill.")
SUMMARY_CHARS = 3200        # the notice body stays well under the HITL body limit


def _summary_path(sr: Path) -> Path:
    return ap_dir(sr) / DENIAL_SUMMARY


def _summary_entries(sr: Path) -> list[dict]:
    try:
        data = json.loads(_summary_path(sr).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return []
    return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []


def _summary_add(sr: Path, row: dict, ref: str, day: str, denials: list[dict]) -> None:
    """Remember a run's unclassified denials once: a repeated call for the same run adds nothing."""
    have = _summary_entries(sr)
    keys = {e.get("key") for e in have}
    new = []
    for n, d in enumerate(denials):
        key = f"{row['run_id']}|{d.get('_idx', n)}"
        if key not in keys:
            new.append({"key": key, "day": day, "run": ref, **{k: d[k] for k in SUMMARY_FIELDS if d.get(k)}})
    if not new:
        return
    kept = (have + new)[-SUMMARY_KEEP:]
    if len(have) + len(new) > SUMMARY_KEEP:
        _log(sr, "denial_summary_trimmed", dropped=len(have) + len(new) - SUMMARY_KEEP)
    _write_private(_summary_path(sr), json.dumps(kept))


def _denial_summary(sr: Path, items: "_Items", out: dict) -> None:
    """Open one notice for the unclassified denials of the days before today, then forget them."""
    entries = _summary_entries(sr)
    today = _iso(items.now)[:10]
    due = [e for e in entries if str(e.get("day", "")) < today]
    if not due:
        return
    days = sorted({str(e.get("day")) for e in due})
    groups: dict[tuple, int] = {}
    for e in due:
        k = (str(e.get("day")), str(e.get("run")), *(str(e.get(f, "")) for f in SUMMARY_FIELDS))
        groups[k] = groups.get(k, 0) + 1
    lines = []
    for (day, run, tool, prefix, path_class, kind), n in sorted(groups.items()):
        lines.append(f"- {day} run {run} x{n}: {tool or '?'}"
                     + "".join(f", {label} {val}" for label, val in
                               (("command prefix", prefix), ("path class", path_class), ("kind", kind)) if val))
    shown, size = [], 0
    for line in lines[:SUMMARY_LINES]:
        size += len(line) + 1
        if size > SUMMARY_CHARS:
            break
        shown.append(line)
    if len(lines) > len(shown):
        shown.append(f"- ... {len(lines) - len(shown)} more group(s) not listed; each is on its run record")
    summary_denials = [
        {
            "day": day, "run_id": run, "count": n, "tool": tool or "?",
            "command_prefix": prefix, "path_class": path_class, "kind": kind,
        }
        for (day, run, tool, prefix, path_class, kind), n in sorted(groups.items())[:30]
    ]
    item = items.post_notice(
        hitl_type="permission_admin", title=f"{len(due)} unclassified denied request(s) on {', '.join(days)}",
        body=SUMMARY_HEADER + "\n" + "\n".join(shown),
        payload={
            "kind": "hard_gate",
            "subtype": "denial_summary",
            "denial_count": len(due),
            "days": list(days),
            "denials": summary_denials,
            "choice_effects": {
                "noted": {"label": "知道了", "effect": "仅确认已知晓，不改权限，不改 run。", "reversible": True, "next": "无"},
            },
        },
        urgency="normal", gate="GATE", origin={"kind": "notice", "source": "autopilot:denial_summary"})
    out["items_summary"] = item["id"]
    _write_private(_summary_path(sr), json.dumps([e for e in entries if e not in due]))


# -- step helpers ---------------------------------------------------------------------------


def _git(worktree: str | Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess | None:
    cmd = ["git", "-C", str(worktree), *args]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=max(30, timeout))
        except (OSError, subprocess.SubprocessError):
            return None
    except (OSError, subprocess.SubprocessError):
        return None


_HEX_SHA_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")


def _read_regular_single_line(path: Path, limit: int = 512) -> tuple[bool, str]:
    """Safely read a single line from a regular non-symlink file without blocking on FIFOs."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return False, ""
    fh = None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False, ""
        fh = os.fdopen(fd, "r", encoding="utf-8")
        with fh:
            line = fh.readline(limit)
            if fh.read(1):
                return False, ""
            return True, line.rstrip("\r\n")
    except (OSError, UnicodeDecodeError):
        return False, ""
    finally:
        if fh is None:
            try:
                os.close(fd)
            except OSError:
                pass


def _read_git_head_branch(worktree: Path) -> tuple[bool, str | None]:
    """Read branch from `.git/HEAD` directly without spawning git.

    Returns `(handled, branch)`: `handled=True` when `.git` is a regular dir/file at
    `worktree` and `HEAD` was safely read (with `branch=None` for detached/non-branch refs);
    `handled=False` when `.git` is absent or non-standard so callers fall back to `git`.
    """
    git_entry = worktree / ".git"
    if git_entry.is_symlink():
        return False, None
    git_dir: Path | None = None
    if git_entry.is_dir():
        git_dir = git_entry
    elif git_entry.is_file():
        ok_git, raw_line = _read_regular_single_line(git_entry)
        if not ok_git:
            return False, None
        line = raw_line.strip()
        if not line.startswith("gitdir:"):
            return False, None
        raw_dir = line[len("gitdir:"):].strip()
        if not raw_dir:
            return False, None
        cand = Path(raw_dir)
        if cand.is_absolute():
            git_dir = cand
        else:
            cur = worktree
            for part in cand.parts:
                if part in ("", "."):
                    continue
                cur = cur / part
                if cur.is_symlink():
                    return False, None
            git_dir = cur
    if git_dir is None or git_dir.is_symlink() or not git_dir.is_dir():
        return False, None
    head_file = git_dir / "HEAD"
    commondir_file = git_dir / "commondir"
    objects_dir = git_dir / "objects"
    if head_file.is_symlink() or commondir_file.is_symlink() or objects_dir.is_symlink():
        return False, None
    if not (objects_dir.is_dir() or commondir_file.is_file()):
        return False, None
    ok_head, head_txt = _read_regular_single_line(head_file)
    if not ok_head or not head_txt:
        return False, None
    prefix = "ref: refs/heads/"
    if head_txt.startswith(prefix):
        branch = head_txt[len(prefix):].strip()
        if not branch or any(ord(c) < 32 or ord(c) == 127 for c in branch):
            return False, None
        return True, branch
    return (True, None) if _HEX_SHA_RE.match(head_txt.strip()) else (False, None)


def _git_branch(worktree: str | None) -> str | None:
    """Current branch of a worktree, None when it cannot be read (detached HEAD included)."""
    if not worktree:
        return None
    wt = Path(worktree)
    if not wt.is_dir():
        return None
    handled, branch = _read_git_head_branch(wt)
    if handled:
        return branch
    proc = _git(worktree, "symbolic-ref", "--short", "-q", "HEAD", timeout=15)
    out = proc.stdout.strip() if proc is not None else ""
    return out if proc is not None and proc.returncode == 0 and out else None


def _directory_id(worktree: str | Path) -> list[int] | None:
    """Compare directory identity across queued launches and resumes, including a replacement at the same path."""
    try:
        info = Path(worktree).stat()
    except OSError:
        return None
    return [info.st_dev, info.st_ino]


def _repo_entries(row: dict, ap: dict | None = None) -> list[dict]:
    """Normalized repo clone entries for single-repo (legacy or new) and multi-repo runs."""
    return worktree_state.repo_entries(row, ap if ap is not None else _ap(_sa(row)))


def _is_plain_workspace(row: dict, ap: dict | None = None) -> bool:
    """True when a background row targets a 0-repo non-git workspace directory."""
    sa = _sa(row)
    ap = ap if ap is not None else _ap(sa)
    return (row.get("kind") != "scheduled" and not row.get("branch")
            and bool(sa.get("plain_directory")) and not _repo_entries(row, ap))


def _head_code(row: dict) -> str | None:
    """None when the worktree's HEAD is on the row's branch (or plain workspace is intact); else why a resume is not safe."""
    sa = _sa(row)
    ap = _ap(sa)
    if row.get("kind") == "scheduled":
        current = _git_branch(row.get("worktree"))
        if current is None or not row.get("branch"):
            return "head_unreadable"
        saved = sa.get("directory_id")
        if not saved or saved != _directory_id(row["worktree"]) or sa.get("cwd") != row["worktree"]:
            return "head_unreadable"
        return None if current == row["branch"] else "head_moved"
    if _is_plain_workspace(row, ap):
        wt = row.get("worktree")
        saved = sa.get("directory_id")
        if not wt or not Path(wt).is_dir() or not saved or saved != _directory_id(wt):
            return "head_unreadable"
        if sa.get("cwd") and sa.get("cwd") != wt:
            return "head_unreadable"
        if os.path.lexists(Path(wt) / ".git") or _git_branch(wt) is not None:
            return "head_unreadable"
        return None
    if isinstance(ap.get("repos"), list) and ap["repos"]:
        wt = row.get("worktree")
        if not wt or not Path(wt).is_dir() or not row.get("branch"):
            return "head_unreadable"
        saved = sa.get("directory_id")
        if saved and (saved != _directory_id(wt) or (sa.get("cwd") and sa.get("cwd") != wt)):
            return "head_unreadable"
        entries = _repo_entries(row, ap)
        if not entries:
            return "head_unreadable"
        for entry in entries:
            branch = entry.get("branch")
            current = _git_branch(entry.get("clone"))
            if current is None or not branch:
                return "head_unreadable"
            if current != branch:
                return "head_moved"
        return None
    current = _git_branch(row.get("worktree"))
    if current is None or not row.get("branch"):
        return "head_unreadable"
    return None if current == row["branch"] else "head_moved"


def _session(row: dict) -> str | None:
    """The host session a resume continues: the recorded one, else the id assigned before launch."""
    return row.get("session_id") or _sa(row).get("session_id")


def _ahead_count(clone: str | Path | None, base: str | None) -> int | None:
    if not clone or not base:
        return None
    ahead = _git(clone, "rev-list", "--count", f"{base}..HEAD")
    if ahead is None or ahead.returncode != 0:
        return None
    try:
        return int(ahead.stdout.strip() or 0)
    except ValueError:
        return None


def _changed_entries(row: dict, ap: dict) -> list[dict] | None:
    """Repo clone entries with >= 1 commit ahead of their `base`; None if any clone cannot be read."""
    changed: list[dict] = []
    for entry in _repo_entries(row, ap):
        ahead = _ahead_count(entry.get("clone"), entry.get("base"))
        if ahead is None:
            return None
        if ahead > 0:
            changed.append(entry)
    return changed


def _is_own_brought_ancestor(repo: str | Path, clone: str | Path, have_sha: str,
                             head_sha: str, ap: dict) -> bool:
    """True when `repo`'s existing branch ref equals the exact SHA this run previously brought back
    and is an ancestor of `clone`'s current HEAD (safe fast-forward update, never overwrites others)."""
    brought = ap.get("brought_back_shas")
    expected = brought.get(str(repo)) if isinstance(brought, dict) else None
    if not expected or have_sha != expected:
        return False
    anc = _git(clone, "merge-base", "--is-ancestor", have_sha, head_sha)
    return anc is not None and anc.returncode == 0


def _is_own_brought_rebase(repo: str | Path, have_sha: str, ap: dict) -> bool:
    """True when rebase-resolution is active for this run and `repo`'s existing branch ref
    still points to the exact SHA this run previously brought back."""
    if not (ap.get("last_continue_reason") == "rebase_conflict" or ap.get("allow_rebase_update") is True):
        return False
    brought = ap.get("brought_back_shas")
    expected = brought.get(str(repo)) if isinstance(brought, dict) else None
    return bool(expected and have_sha == expected)


def _repo_fork_point(repo: str | Path, have_sha: str, base: str | None,
                     base_branch: str | None = None) -> str | None:
    """Return the closest merge-base commit where `have_sha` diverges from `repo`'s single
    resolved base branch (or `base`). Resolves one branch family strictly: explicit
    `base_branch`, else `origin/HEAD`, else `main`, else `master`."""
    if not _HEX_SHA_RE.match(have_sha):
        return None
    if base and not _HEX_SHA_RE.match(base):
        return None

    def _existing(refs: tuple[str, ...]) -> list[str]:
        found: list[str] = []
        for ref in refs:
            chk = _git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
            if chk is not None and chk.returncode == 0:
                found.append(ref)
        return found

    candidates: list[str] = []
    if base_branch:
        candidates = _existing((f"refs/heads/{base_branch}", f"refs/remotes/origin/{base_branch}"))
    else:
        sym = _git(repo, "symbolic-ref", "--short", "-q", "refs/remotes/origin/HEAD")
        if sym is not None and sym.returncode == 0:
            name = sym.stdout.strip()
            if name.startswith("origin/"):
                short = name[len("origin/"):]
                candidates = _existing((f"refs/heads/{short}", f"refs/remotes/origin/{short}"))
        if not candidates:
            candidates = _existing(("refs/heads/main", "refs/remotes/origin/main"))
        if not candidates:
            candidates = _existing(("refs/heads/master", "refs/remotes/origin/master"))
    best_mb: str | None = None
    best_dist: int | None = None
    seen_mbs: set[str] = set()
    for ref in candidates:
        mb = _git(repo, "merge-base", have_sha, ref)
        if mb is None or mb.returncode != 0:
            continue
        mb_sha = mb.stdout.strip()
        if not mb_sha or not _HEX_SHA_RE.match(mb_sha) or mb_sha in seen_mbs:
            continue
        seen_mbs.add(mb_sha)
        if base:
            anc = _git(repo, "merge-base", "--is-ancestor", base, mb_sha)
            if anc is None or anc.returncode != 0:
                continue
        dist_res = _git(repo, "rev-list", "--count", f"{mb_sha}..{have_sha}")
        if dist_res is None or dist_res.returncode != 0:
            continue
        try:
            dist = int(dist_res.stdout.strip() or 0)
        except ValueError:
            continue
        if best_dist is None or dist < best_dist:
            best_mb, best_dist = mb_sha, dist
    if best_mb is not None:
        return best_mb
    if base:
        anc = _git(repo, "merge-base", "--is-ancestor", base, have_sha)
        if anc is not None and anc.returncode == 0:
            return base
    return None


def _neutral_git_bytes(repo_dir: str | Path, *args: str,
                       input_bytes: bytes | None = None,
                       timeout: int = 60) -> subprocess.CompletedProcess | None:
    """Run git with neutralized config, scrubbed env, and bytes I/O."""
    cmd = ["git", "-C", str(repo_dir), *_neutral(), *args]
    try:
        return subprocess.run(
            cmd,
            input=input_bytes,
            capture_output=True,
            stdin=None if input_bytes is not None else subprocess.DEVNULL,
            timeout=timeout,
            env=_save_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _commit_raw_signature(repo_dir: str | Path, commit_sha: str) -> tuple[tuple[str, str, str, str], ...] | None:
    """Return a sorted structural signature `(old_mode, new_mode, status, path)` per file touched
    by `commit_sha` via `diff-tree --raw -z --no-renames --ignore-submodules=none`.
    Omits blob SHAs for regular files so clean rebases stay invariant, while keeping gitlink
    OIDs when a submodule (`160000`) changes."""
    raw = _neutral_git_bytes(
        repo_dir,
        "diff-tree",
        "--root",
        "--no-renames",
        "--ignore-submodules=none",
        "--no-commit-id",
        "-r",
        "-z",
        commit_sha,
    )
    if raw is None or raw.returncode != 0:
        return None
    tokens = raw.stdout.split(b"\0")
    # Remove trailing empty element after the final NUL byte.
    if tokens and tokens[-1] == b"":
        tokens.pop()
    if len(tokens) % 2 != 0:
        return None
    entries: list[tuple[str, str, str, str]] = []
    for i in range(0, len(tokens), 2):
        meta = tokens[i].decode("ascii", errors="ignore")
        path = tokens[i + 1].decode("utf-8", errors="surrogateescape")
        if not meta.startswith(":"):
            return None
        parts = meta[1:].split()
        if len(parts) != 5:
            return None
        old_mode, new_mode, old_oid, new_oid, status = parts
        if old_mode == "160000" or new_mode == "160000":
            status = f"{status}:{old_oid}->{new_oid}"
        entries.append((old_mode, new_mode, status, path))
    return tuple(sorted(entries))


def _commit_patch_ids(repo_dir: str | Path, start_sha: str, end_sha: str,
                      *, expected_count: int | None = None
                      ) -> list[tuple[str, tuple[tuple[str, str, str, str], ...]]] | None:
    """Compute ordered verbatim patch-ids paired with `--raw -z` structural signatures for every
    commit in `start_sha..end_sha`. Fails closed (None) if SHAs are invalid, the range is empty,
    contains merges, misses/exceeds `expected_count`, or includes any commit with no patch-id."""
    if not (_HEX_SHA_RE.match(start_sha) and _HEX_SHA_RE.match(end_sha)):
        return None
    rev_range = f"{start_sha}..{end_sha}"
    revs = _neutral_git_bytes(repo_dir, "rev-list", "--reverse", rev_range)
    if revs is None or revs.returncode != 0:
        return None
    all_commits = [line.decode("ascii", errors="ignore").strip() for line in revs.stdout.splitlines() if line.strip()]
    if not all_commits or (expected_count is not None and len(all_commits) != expected_count):
        return None
    non_merges = _neutral_git_bytes(repo_dir, "rev-list", "--no-merges", "--reverse", rev_range)
    if non_merges is None or non_merges.returncode != 0:
        return None
    nm_commits = [line.decode("ascii", errors="ignore").strip() for line in non_merges.stdout.splitlines() if line.strip()]
    if len(nm_commits) != len(all_commits):
        return None
    # Use `git log --format=commit %H -p` (no message body, no renames, no ext-diff,
    # no textconv, no color, ignore-submodules=none) with neutral diff settings and bytes
    # output so repo-local config, commit message text, or non-UTF-8 content cannot distort
    # patch-ids, run commands, or crash.
    log_proc = _neutral_git_bytes(
        repo_dir,
        "-c", "color.ui=false",
        "-c", "diff.noprefix=false",
        "-c", "diff.mnemonicPrefix=false",
        "-c", "diff.algorithm=myers",
        "-c", "diff.renames=false",
        "-c", "diff.ignoreSubmodules=none",
        "log",
        "--no-color",
        "--format=commit %H",
        "-p",
        "--no-merges",
        "--no-renames",
        "--ignore-submodules=none",
        "--binary",
        "--no-ext-diff",
        "--no-textconv",
        "-U3",
        "--reverse",
        rev_range,
    )
    if log_proc is None or log_proc.returncode != 0 or not log_proc.stdout:
        return None
    pid = _neutral_git_bytes(repo_dir, "patch-id", "--verbatim", input_bytes=log_proc.stdout)
    if pid is None or pid.returncode != 0:
        return None
    by_commit: dict[str, str] = {}
    for raw_line in pid.stdout.splitlines():
        parts = raw_line.decode("ascii", errors="ignore").split()
        if len(parts) < 2:
            continue
        patch_id, commit_sha = parts[0], parts[1]
        if not _HEX_SHA_RE.match(patch_id) or commit_sha in by_commit:
            return None
        by_commit[commit_sha] = patch_id
    if set(by_commit) != set(nm_commits):
        return None
    result: list[tuple[str, tuple[tuple[str, str, str, str], ...]]] = []
    for sha in nm_commits:
        sig = _commit_raw_signature(repo_dir, sha)
        if sig is None:
            return None
        result.append((by_commit[sha], sig))
    return result


def _is_own_rebased_in_repo(repo: str | Path, clone: str | Path, have_sha: str,
                            head_sha: str, base: str | None, ap: dict,
                            base_branch: str | None = None) -> bool:
    """True (fail-closed) when `repo`'s branch holds the exact ordered verbatim patch-equivalent
    commit sequence from `clone` after a rebase in `repo` onto `base` or a descendant of `base`:
    `brought_back_shas[repo]` exists, `clone`'s HEAD exactly matches the brought-back clone
    SHA, and neither side has merges or empty commits."""
    brought = ap.get("brought_back_shas")
    expected = brought.get(str(repo)) if isinstance(brought, dict) else None
    if not expected or not base:
        return False
    if not (_HEX_SHA_RE.match(base) and _HEX_SHA_RE.match(head_sha) and _HEX_SHA_RE.match(have_sha)):
        return False
    brought_clone = ap.get("brought_back_clone_shas")
    clone_expected = (
        brought_clone.get(str(repo))
        if isinstance(brought_clone, dict) and brought_clone.get(str(repo))
        else expected
    )
    if head_sha != clone_expected:
        return False
    clone_ids = _commit_patch_ids(clone, base, head_sha)
    if not clone_ids:
        return False
    fork_point = _repo_fork_point(repo, have_sha, base, base_branch=base_branch)
    if not fork_point:
        return False
    repo_ids = _commit_patch_ids(repo, fork_point, have_sha, expected_count=len(clone_ids))
    return repo_ids == clone_ids


def _branch_ready(row: dict, ap: dict) -> str | None:
    """None when >= 1 repo clone has commits ahead of its base and 0 clones are moved/unreadable/pushed/conflicting."""
    code = _head_code(row)
    if code:
        return code
    entries = _repo_entries(row, ap)
    if not entries:
        return "head_unreadable"
    total_ahead = 0
    push_or_conflict: str | None = None
    for entry in entries:
        clone, branch, base, repo = entry.get("clone"), entry.get("branch"), entry.get("base"), entry.get("repo")
        ahead = _ahead_count(clone, base)
        if ahead is None or not branch:
            return "head_unreadable"
        total_ahead += ahead
        up = _git(clone, "rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}")
        remotes = _git(clone, "for-each-ref", "--format=%(refname)", "refs/remotes")
        if up is None or remotes is None:
            return "head_unreadable"
        if push_or_conflict is None and (up.returncode == 0 or remotes.stdout.strip()):
            push_or_conflict = "branch_pushed"
        if push_or_conflict is None and repo and Path(repo).is_dir():
            head = _git(clone, "rev-parse", "HEAD")
            have = _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")
            if head is not None and head.returncode == 0 and have is not None and have.returncode == 0:
                have_sha, head_sha = have.stdout.strip(), head.stdout.strip()
                if (have_sha != head_sha
                        and not _is_own_brought_ancestor(repo, clone, have_sha, head_sha, ap)
                        and not _is_own_brought_rebase(repo, have_sha, ap)
                        and not _is_own_rebased_in_repo(
                            repo, clone, have_sha, head_sha, base, ap,
                            base_branch=entry.get("base_branch") or ap.get("base_branch"),
                        )):
                    push_or_conflict = "branch_exists"
    if total_ahead < 1:
        return "no_commits"
    return push_or_conflict


def _prompt_file(sr: Path, name: str, text: str) -> str:
    # Each answer or message remains part of the handoff brief even after a later turn.
    return str(_write_private(ap_dir(sr) / "prompts" / f"{name}-{uuid.uuid4().hex}.md", text))


def _escalate(store: RunStore, items: _Items, row: dict, code: str, out: dict,
              from_status: str = "interrupted") -> None:
    """-> manual with an H6 item; marks the row processed so `_finished` does not repeat it."""
    sa = _sa(row)
    ap = _ap(sa)
    ap["processed"] = "manual"
    prev_hold = bool(ap.get("hold_messages"))
    queued_msgs = _queued_messages(items.sr, row["run_id"])
    # An inbox is not authorization to bypass a failed fresh-start check.
    fresh_start_hold = bool(row["kind"] == "background" and row.get("host") and not _session(row))
    has_answer_msg = any(p.name.startswith(ANSWER_FILE) for p, _t in queued_msgs)
    if fresh_start_hold or has_answer_msg:
        ap["hold_messages"] = True
    if store.transition(row["run_id"], [from_status], "manual", error_code=code, error_detail=code,
                        wait_reason=None, resume_after=None, start_args=sa):
        if ap.get("prep"):
            _record_prep_failure(items.sr, row, ap["prep"], code, f"prep escalated ({code})")
            return  # prep failures settle quietly without opening H6 notices
        if ap.get("diagnose"):
            return  # handled by _diagnose_finished meta-failure fallback
        cur_row = store.get_run(row["run_id"])
        ignore_synthetic_hold = fresh_start_hold and not prev_hold and not queued_msgs
        if cur_row is not None and _handle_manual_timeout_or_runner(
            items.sr, store, cur_row, sa, ap, code, out, items.now,
            ignore_hold_messages=ignore_synthetic_hold,
        ):
            return
        guard_row = cur_row or row
        allow, block_reason = pre_hitl_guard(
            items.sr, store, row=guard_row, work_item_id=guard_row.get("work_item_ref"),
            code=code, outcome=_outcome(items.sr, guard_row),
            hard_gate=code in failure_triage.HARD_GATE_ERROR_CODES,
            ignore_hold_messages=ignore_synthetic_hold,
        )
        if not allow:
            _apply_h6_guard_suppression(
                items.sr, store, guard_row, sa, ap, code, block_reason or "blocked", out, items.now, persist=True,
            )
            return
        item = _open_h6_safe(
            items.sr, store, items, guard_row, sa, ap, code, items.now, persist=True,
        )
        if item is None:
            return
        sa = _sa(store.get_run(row["run_id"]))
        if item.get("channel") != "ops_recovery":
            _ap(sa)["items"] = [*_ap(sa).get("items", []), item["id"]]
            _ap(sa)["outcome"] = item["outcome"]
        store.set_fields(row["run_id"], start_args=sa)
        out["manual"].append({"run_id": row["run_id"], "code": code})


def _total_ahead_for_run(row: dict, ap: dict | None = None) -> int:
    """Total commits ahead of base across all repo entries for a run."""
    run_ap = ap if ap is not None else _ap(_sa(row))
    total_ahead = 0
    for entry in _repo_entries(row, run_ap):
        ahead = _ahead_count(entry.get("clone"), entry.get("base"))
        if ahead is not None and ahead > 0:
            total_ahead += ahead
    return total_ahead


def _is_truly_empty_worktree(
    row: dict,
    ap: dict,
    report: dict | None,
    *,
    wt_missing: bool = False,
    total_ahead: int | None = None,
) -> bool:
    """Return True only when a run has no local commits/files, no commits ahead, and no brought-back SHAs."""
    if ap.get("brought_back_shas"):
        return False
    if wt_missing:
        return True
    if report is None:
        return False
    ahead = _total_ahead_for_run(row, ap) if total_ahead is None else total_ahead
    return (
        int(report.get("commits") or 0) == 0
        and int(report.get("files") or 0) == 0
        and ahead == 0
    )


def _handle_manual_timeout_or_runner(
    sr: Path,
    store: RunStore,
    row: dict,
    sa: dict,
    ap: dict,
    code: str,
    out: dict,
    now: dt.datetime | None = None,
    *,
    ignore_hold_messages: bool = False,
) -> bool:
    """Auto-clean empty timeout/runner folders (with retry) and auto-resume timeout runs with commits.

    Returns True when the run was handled automatically and no H6 card should be opened."""
    if code not in ("timeout", "runner", "no_commits"):
        return False
    if ap.get("repro") or ap.get("prep") or ap.get("diagnose"):
        return False
    if row.get("kind") == "scheduled" or _is_plain_workspace(row, ap):
        return False
    if ap.get("custody") in ("abandoned", "releasing", "released", "stopped"):
        return False
    if _effective_liveness(row) != "exited":
        return False
    outcome = ap.get("outcome") or _outcome(sr, row)
    if run_outcome.asks(outcome):
        return False
    queued_msgs = _queued_messages(sr, row["run_id"])
    if _has_undelivered_answer(sr, row, outcome) or queued_msgs:
        return False
    if ap.get("hold_messages") and not ignore_hold_messages:
        return False
    wt = row.get("worktree")
    wt_missing = not wt or not Path(wt).exists()
    report = None if wt_missing else _work_report(row, ap)
    if not wt_missing and report is None:
        return False
    commits = 0 if wt_missing else int(report.get("commits") or 0)
    files = 0 if wt_missing else int(report.get("files") or 0)
    total_ahead = 0 if wt_missing else _total_ahead_for_run(row, ap)
    has_brought_back = bool(ap.get("brought_back_shas"))
    is_empty = _is_truly_empty_worktree(row, ap, report, wt_missing=wt_missing, total_ahead=total_ahead)
    if code == "no_commits":
        silent_empty_outcome = (
            not (isinstance(outcome, dict) and outcome.get("structured"))
            and not str((outcome or {}).get("summary") or "").strip()
            and not str((outcome or {}).get("message") or "").strip()
            and _result_file(sr, row, run_outcome.RESULT_FILE) is None
        )
        if not (is_empty and silent_empty_outcome):
            return False
    if is_empty:
        old_wt = wt
        retries = int(ap.get("auto_empty_retries") or 0)
        max_empty_retries = 1 if code == "no_commits" else 2
        if retries < max_empty_retries and ap.get("item") and sa.get("prompt_file"):
            next_sa = copy.deepcopy(sa)
            next_ap = _ap(next_sa)
            next_ap["auto_empty_retries"] = retries + 1
            next_ap["already_linked"] = True
            next_ap.pop("cleaned", None)
            next_ap.pop("processed", None)
            next_ap.pop("hold_messages", None)
            next_ap.pop("resume", None)
            next_sa.pop("cwd", None)
            next_sa.pop("directory_id", None)
            next_sa.pop("session_id", None)
            if store.transition(
                row["run_id"], ["manual"], "queued",
                error_code=None, error_detail=None, wait_reason=None, resume_after=None,
                worktree=None, session_id=None, start_args=next_sa,
                exclude_custody=("abandoned", "releasing", "released", "stopped"),
            ):
                if not wt_missing and _inside(sr, old_wt):
                    shutil.rmtree(old_wt, ignore_errors=True)
                sa.clear()
                sa.update(next_sa)
                ap.clear()
                ap.update(_ap(sa))
                sa["autopilot"] = ap
                wake.drop(sr, f"empty-{code}-retry-{row['run_id']}")
                out["cleaned"].append(row["run_id"])
                out["requeued"].append({"run_id": row["run_id"], "reason": f"empty_{code}_retry",
                                        "attempt": retries + 1})
                return True
            return False
        if code == "no_commits":
            return False
        next_sa = copy.deepcopy(sa)
        next_ap = _ap(next_sa)
        next_ap["cleaned"] = True
        next_ap["processed"] = "done"
        if store.transition(
            row["run_id"], ["manual"], "done", error_code=code,
            error_detail=f"empty_worktree_cleaned:{code}", start_args=next_sa,
            exclude_custody=("abandoned", "releasing", "released", "stopped"),
        ):
            if not wt_missing and _inside(sr, old_wt):
                shutil.rmtree(old_wt, ignore_errors=True)
            sa.clear()
            sa.update(next_sa)
            ap.clear()
            ap.update(_ap(sa))
            sa["autopilot"] = ap
            try:
                hitl.record_ops_recovery(
                    sr,
                    code=f"empty_worktree_{code}",
                    title=f"Empty worktree cleaned after retries exhausted ({code}) for {row.get('work_item_ref') or row['run_id']}",
                    detail=(
                        f"empty_worktree_cleaned:{code} "
                        f"(retries={retries}, has_item={bool(ap.get('item'))}, has_prompt={bool(sa.get('prompt_file'))})"
                    ),
                    source="empty_worktree_cleanup",
                    action="retries_exhausted",
                    work_item_id=row.get("work_item_ref"),
                    run_id=row["run_id"],
                    now=now,
                )
            except Exception:  # noqa: BLE001 - best-effort ops channel never blocks tick
                pass
            out["cleaned"].append(row["run_id"])
            return True
        return False
    effective_commits = max(commits, total_ahead)
    if code == "timeout" and (effective_commits > 0 or (has_brought_back and not wt_missing)) and _head_code(row) is None:
        resumes = int(ap.get("auto_timeout_resumes") or 0)
        use_resume = bool(_session(row))
        orig_prompt_path = ap.get("orig_prompt_file") or sa.get("prompt_file")
        if resumes < 2 and (use_resume or orig_prompt_path):
            commit_desc = (
                f"{effective_commits} commit(s)"
                if effective_commits > 0
                else "existing brought-back work"
            )
            guidance = (
                f"Previous run timed out with {commit_desc} already saved on the branch "
                f"(auto-resume {resumes + 1}/2). Review the current branch state, finish any "
                "remaining work and tests, commit locally, and finish cleanly."
            )
            if use_resume:
                prompt_text = _resume_text(ap, guidance)
                ok_prompt = True
            else:
                try:
                    cwd_val = sa.get("cwd")
                    wt_val = row.get("worktree")
                    cwd_ok = bool(cwd_val and wt_val and Path(cwd_val).samefile(wt_val))
                except (TypeError, OSError, ValueError):
                    cwd_ok = False
                if cwd_ok:
                    try:
                        pfile = Path(orig_prompt_path)
                        orig_task = (pfile.read_text(encoding="utf-8")
                                     if pfile.is_file() and not pfile.is_symlink() else "")
                    except (KeyError, TypeError, OSError, ValueError):
                        orig_task = ""
                    ok_prompt = bool(orig_task.strip())
                else:
                    orig_task = ""
                    ok_prompt = False
                prompt_text = _resume_text(ap, RESUME_PREAMBLE, orig_task, guidance) if ok_prompt else ""
            if ok_prompt:
                next_sa = copy.deepcopy(sa)
                next_ap = _ap(next_sa)
                next_ap["auto_timeout_resumes"] = resumes + 1
                if not use_resume and orig_prompt_path:
                    next_ap["orig_prompt_file"] = str(orig_prompt_path)
                next_ap["resume"] = {
                    "prompt_file": _prompt_file(sr, f"{row['run_id']}-to{resumes + 1}", prompt_text),
                    "reason": "timeout_resume" if use_resume else "restart",
                    **({"auto_continue": True} if not use_resume else {}),
                }
                next_ap.pop("processed", None)
                next_ap.pop("hold_messages", None)
                if store.transition(
                    row["run_id"], ["manual"], "queued",
                    error_code=None, error_detail=None, wait_reason=None, resume_after=None,
                    start_args=next_sa, exclude_custody=("abandoned", "releasing", "released", "stopped"),
                ):
                    sa.clear()
                    sa.update(next_sa)
                    ap.clear()
                    ap.update(_ap(sa))
                    sa["autopilot"] = ap
                    wake.drop(sr, f"timeout-resume-{row['run_id']}")
                    out["requeued"].append({"run_id": row["run_id"], "reason": "timeout_with_commits_resume",
                                            "attempt": resumes + 1})
                    return True
    return False


def _liveness_state(row: dict) -> str:
    """Tri-state liveness ('live' | 'exited' | 'unverifiable') across agent and launcher processes."""
    return liveness.row_liveness(row)


def _alive(row: dict) -> bool:
    """True only when a recorded agent or launcher process is verified live."""
    return _liveness_state(row) == "live"


def _effective_liveness(row: dict) -> str:
    """Tri-state liveness honoring test overrides of `_alive` while preserving `'unverifiable'`."""
    state = _liveness_state(row)
    if state == "live" and not _alive(row):
        return "exited"
    return state


def _check_liveness(store: RunStore, now: dt.datetime, reader: Any, out: dict) -> None:
    """A running row is interrupted only when its process is verified exited. Unverifiable liveness
    never authorizes autonomous retry and is surfaced as a warning. A changed boot identity only
    names the reason when no live process remains."""
    boot = liveness.boot_time(reader)
    for row in _rows(store, "running"):
        reason = None
        changed = bool(row.get("boot_time") and boot and row["boot_time"] != boot)
        launcher = (_sa(row).get("autopilot") or {}).get("launcher")
        if row.get("pid") or launcher:
            state = _effective_liveness(row)
            if state == "unverifiable":
                out["warnings"].append(
                    f"{row['run_id']}: process liveness is unverifiable; skipping autonomous retry"
                )
                continue
            if state == "exited":
                reason = "boot_changed" if changed else "pid_gone"
        elif (_age_s(row.get("updated_at"), now) or 0) > STARTING_GRACE_S:
            reason = "boot_changed" if changed else "no_process"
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


def _expire_notices(sr: Path, cfg: dict, now: dt.datetime, out: dict) -> None:
    ttl = cfg.get("hitl_notice_ttl_days", autopilot_config.DEFAULTS["hitl_notice_ttl_days"])
    if ttl is None:
        return
    res = hitl.sweep(
        sr, older_than_days=ttl, notices=True, noted_notices=False,
        stale_runs=False, apply=True, by="autopilot", now=now,
    )
    out["expired_notices"] = res["closed"]


def _archive_stale_suggestions(
    cfg: dict,
    now: dt.datetime,
    out: dict,
    intake_archive_stale: Callable[..., dict | None] | None,
) -> None:
    """Zero-token TTL sweep archiving open `suggestion`-bucket work items older than `suggestion_archive_ttl_days`."""
    if intake_archive_stale is None:
        return
    ttl = cfg.get("suggestion_archive_ttl_days", autopilot_config.DEFAULTS["suggestion_archive_ttl_days"])
    if ttl is None:
        return
    res = intake_archive_stale(bucket="suggestion", days=ttl, by="autopilot", now_dt=now)
    if not isinstance(res, dict):
        res = {}
    archived = list(res.get("archived") or [])
    count = int(res.get("count") if res.get("count") is not None else len(archived))
    out["archived_suggestions"] = {"days": ttl, "count": count, "archived": archived}


def _answer_prompt(a: dict) -> str:
    text = (a.get("answer_text") or a.get("answer") or "").strip()
    if (a.get("origin") or {}).get("mode") == "deferred_tool":  # the run needs the question it asked
        return f"You asked: {a.get('title') or ''}\n{a.get('body') or ''}\nThe owner answered: {text}".strip()
    return text


def _resume_text(ap: dict, *parts: str) -> str:
    """The prompt of a resume. An item run is told again how to report: its first prompt may be older than
    the rule, and the file of the stop before is gone (`quota_runs._forget_result`)."""
    rules = [f"How to end this run:\n{run_outcome.RULES}"] if ap.get("item") else []
    return "\n\n".join([*parts, *rules])


def _answered_waits(sr: Path, store: RunStore, out: dict, run_ids: list[str] | set[str] | None = None) -> bool:
    """Answered human waits -> `queued` with the answer as the resume prompt (launched after admission)."""
    for row in _target_rows(store, "waiting", run_ids):
        if row.get("wait_reason") != "human":
            continue
        sa = _sa(row)
        ap = _ap(sa)
        seen = set(ap.get("answered", []))
        answers = [a for a in hitl.answers_for_run(sr, row["run_id"])
                   if (a.get("origin") or {}).get("purpose") != NOTICE and a["id"] not in seen]
        if not answers:
            continue
        for a in answers:
            if (a.get("origin") or {}).get("mode") == "deferred_tool":
                # Where a PreToolUse hook can read it. The runner has no deferred-hook support yet,
                # so the run is also resumed with the answer as a plain prompt.
                _write_private(ap_dir(sr) / "answers" / f"{row['run_id']}.json",
                               json.dumps({"item": a["id"], "answer": a.get("answer"),
                                           "text": a.get("answer_text")}))
        ap["answered"] = [*seen, *(a["id"] for a in answers)]
        ap["resume"] = {"prompt_file": _prompt_file(sr, f"{row['run_id']}-answer",
                                                    _resume_text(ap, *(_answer_prompt(a) for a in answers))),
                        "reason": "answer"}
        ap.pop("processed", None)
        if store.transition(row["run_id"], ["waiting"], "queued", wait_reason=None, start_args=sa):
            for a in answers:
                hitl.mark_consumed(sr, a["id"])
            out["answered"].append({"run_id": row["run_id"], "items": [a["id"] for a in answers]})
    return True


def _unbind_pool(row: dict, sa: dict) -> tuple[str | None, dict[str, Any]]:
    """Record the run's current pool in `start_args['quota_tried']` and clear bound host/pool/model/session."""
    old_pool = row.get("pool") or sa.get("pool")
    if old_pool:
        tried = list(sa.get("quota_tried") or [])
        if old_pool not in tried:
            tried.append(old_pool)
        sa["quota_tried"] = tried
    for k in ("host", "pool", "model", "session_id"):
        sa.pop(k, None)
    return old_pool, {"host": None, "pool": None, "model": None, "session_id": None}


def _read_prompt_file(path_raw: Any) -> tuple[Path | None, str]:
    """Read a non-symlink regular prompt file; returns (Path, text) or (None, '')."""
    if not isinstance(path_raw, str) or not path_raw:
        return None, ""
    try:
        p = Path(path_raw)
        if not p.is_file() or p.is_symlink():
            return None, ""
        return p, p.read_text(encoding="utf-8")
    except (OSError, ValueError, TypeError):
        return None, ""


def _build_restart_prompt(sr: Path, row: dict, sa: dict, ap: dict, *, suffix: str,
                          extra_parts: list[str] | tuple[str, ...] = ()) -> str | None:
    """Build a fresh restart prompt preserving original task, continuation prompts, and extra parts.

    Returns the written prompt file path, or None if the original prompt file is missing/unreadable.
    """
    pfile_raw = ap.get("orig_prompt_file") or sa.get("prompt_file")
    pfile, orig_task = _read_prompt_file(pfile_raw)
    if pfile is None or not orig_task.strip():
        return None
    if "orig_prompt_file" not in ap:
        ap["orig_prompt_file"] = str(pfile)
    cont_texts: list[str] = []
    for cp in sa.get("continuation_prompts") or ():
        _, ct = _read_prompt_file(cp)
        if ct.strip():
            cont_texts.append("Follow-up update:\n" + ct)
    parts = [RESUME_PREAMBLE, orig_task, *cont_texts, *(p for p in extra_parts if p and p.strip())]
    return _prompt_file(sr, f"{row['run_id']}-{suffix}", _resume_text(ap, *parts))


def _has_alternate_enabled_pool(sr: Path, row: dict, sched_cfg: dict | None, now: dt.datetime) -> bool:
    """True when at least one enabled, untried, unblocked pool other than the row's current pool is eligible."""
    if not isinstance(sched_cfg, dict):
        return False
    import scheduling
    pools = sched_cfg.get("pools")
    if not isinstance(pools, dict) or not pools:
        return False
    sa = _sa(row)
    old_pool = row.get("pool") or sa.get("pool")
    tried = {p for p in (sa.get("quota_tried") or ()) if isinstance(p, str)}
    if old_pool:
        tried.add(old_pool)
    tt = scheduling.task_type_for(sa.get("kind"), row.get("task_type") or sa.get("task_type"), sched_cfg)
    tt_map = sched_cfg.get("task_types")
    if isinstance(tt_map, dict) and tt and tt in tt_map:
        candidates = [p for p in tt_map[tt] if isinstance(p, str)]
    else:
        candidates = list(pools.keys())
    for name in candidates:
        if name in tried or name not in pools:
            continue
        pcfg = pools.get(name)
        if not isinstance(pcfg, dict) or not pcfg.get("enabled", True):
            continue
        from core.runner.model_tiers import ModelTierError
        try:
            cand_model = scheduling.model_for_pool(sched_cfg, name, tt, state_root=sr) or None
        except ModelTierError:
            cand_model = pcfg.get("model") or None
        if env_health.blocked(sr, f"pool:{name}", now, model=cand_model) is not None:
            continue
        return True
    return False


_RECOVERABLE_H6_CLOSE_REASONS = frozenset(("run_resumed", "superseded", "run_ready", "run_done", "run_failed"))


def _has_resolved_h6_disposition(sr: Path, ap: dict) -> bool:
    """True when a manual run has a Pre-HITL suppression, save/keep disposition, or a resolved H6 for this stop."""
    if ap.get("hitl_suppressed"):
        return True
    save = ap.get("save")
    if isinstance(save, dict) and (save.get("state") in ("kept", "saved") or save.get("reason") == "keep_chosen"):
        return True
    if ap.get("processed") != "manual":
        return False
    ids = ap.get("items") or ()
    for item_id in reversed(ids):
        try:
            item = hitl.get(sr, item_id)
        except Exception:  # noqa: BLE001 - unreadable item conservatively blocks auto-recovery
            return True
        if not isinstance(item, dict) or item.get("gate") != "H6":
            continue
        if item.get("status") not in ("answered", "closed", "resolved"):
            return False
        if item.get("close_reason") in _RECOVERABLE_H6_CLOSE_REASONS:
            return False
        if item.get("answer") == run_outcome.ANSWER_AND_CONTINUE:
            return False
        return True
    return False


def _pool_model_retries(
    sr: Path,
    store: RunStore,
    cfg: dict,
    sched_cfg: dict | None,
    now: dt.datetime,
    out: dict,
) -> None:
    """Auto-recover `manual` `model_not_found` / `pool_disabled` runs when another enabled pool exists.

    Unbinds stale `host`/`pool`/`model`/`session_id` and re-queues the run for fresh pool selection,
    preventing the row from permanently locking `_busy()`. Preserves liveness, prompt, and inbox-answer guards.
    """
    if not isinstance(sched_cfg, dict):
        return
    import quota_runs
    cap = int((cfg.get("resume") or {}).get("max_attempts", 3))
    for row in _rows(store, "manual"):
        code = row.get("error_code")
        if code not in ("model_not_found", "pool_disabled"):
            continue
        if row.get("kind") not in ("background", "scheduled"):
            continue
        sa = _sa(row)
        ap = _ap(sa)
        if (ap.get("diagnose") or ap.get("cleaned")
                or ap.get("custody") in ("abandoned", "releasing", "released", "stopped")
                or _has_resolved_h6_disposition(sr, ap)
                or sa.get("pinned_pool") or quota_runs._quota_gate(sa)):
            continue
        if _effective_liveness(row) != "exited":
            continue
        if ap.get("hold_messages") or _queued_messages(sr, row["run_id"]) or _pending_h6_answer(sr, row):
            continue
        n = int(ap.get("pool_recovery_attempts", 0))
        if n >= cap:
            continue
        if not _has_alternate_enabled_pool(sr, row, sched_cfg, now):
            continue
        if _head_code(row) is not None:
            continue
        cwd = sa.get("cwd")
        if not cwd or not Path(cwd).is_dir():
            continue
        pfile_raw = ap.get("orig_prompt_file") or sa.get("prompt_file")
        pfile, orig_task = _read_prompt_file(pfile_raw)
        if pfile is None or not orig_task.strip():
            continue
        had_session = bool(row.get("session_id") or sa.get("session_id") or sa.get("continuation_prompts")
                           or ap.get("orig_prompt_file"))
        if had_session:
            restart_prompt = _build_restart_prompt(sr, row, sa, ap, suffix=f"poolrec{n + 1}")
            if not restart_prompt:
                continue
            sa["prompt_file"] = restart_prompt
        else:
            sa["prompt_file"] = str(pfile)
        old_pool, clear_fields = _unbind_pool(row, sa)
        ap["pool_recovery_attempts"] = n + 1
        ap.pop("resume", None)
        ap.pop("processed", None)
        ap.pop("auto_continue_stopped", None)
        if store.transition(
            row["run_id"],
            ["manual"],
            "queued",
            wait_reason=None,
            resume_after=None,
            error_code=None,
            error_detail=None,
            start_args=sa,
            exclude_custody=("abandoned", "releasing", "released", "stopped"),
            **clear_fields,
        ):
            out["requeued"].append({
                "run_id": row["run_id"],
                "attempt": n + 1,
                "reason": f"recover_{code}",
                "old_pool": old_pool,
            })
            _log(sr, "pool_model_recovered", run_id=row["run_id"], code=code,
                 old_pool=old_pool, attempt=n + 1)


def _answered_external_waits(sr: Path, store: RunStore, out: dict, run_ids: list[str] | set[str] | None = None) -> bool:
    """Resume runs waiting on external callbacks once all required waits/fan-in groups are satisfied."""
    for row in _target_rows(store, "waiting", run_ids):
        if row.get("wait_reason") != EXTERNAL_WAIT_REASON:
            continue
        if _effective_liveness(row) != "exited":
            continue
        run_id = row["run_id"]
        sa = _sa(row)
        ap = _ap(sa)
        if ap.get("custody") in ("abandoned", "releasing", "released"):
            continue
        seen = set(ap.get("answered_external_waits") or [])
        waits_by_id: dict[str, dict] = {}
        for w in store.list_external_waits(owner_kind="run", owner_id=run_id, limit=200):
            waits_by_id[w["wait_id"]] = w
        for w in store.list_external_waits(run_id=run_id, limit=200):
            waits_by_id[w["wait_id"]] = w
        waits = list(waits_by_id.values())
        if not waits:
            continue

        # Evaluate fan-in per group_id (any/all) and require all ungrouped waits to settle.
        groups_checked: set[str] = set()
        ready_waits: list[dict] = []
        settled_non_resolved: list[dict] = []
        siblings_to_supersede: list[tuple[dict, str]] = []
        all_ready = True
        for w in waits:
            gid = w.get("group_id")
            if gid:
                if gid in groups_checked:
                    continue
                groups_checked.add(gid)
                state = store.group_fan_in_state(gid)
                if not state["satisfied"]:
                    if any(x["status"] in ("pending", "escalated") for x in state["waits"]):
                        all_ready = False
                        break
                    ready_waits.extend(x for x in state["waits"] if x["status"] == "resolved" and x["wait_id"] not in seen)
                    settled_non_resolved.extend(
                        x for x in state["waits"] if x["status"] in ("cancelled", "expired") and x["wait_id"] not in seen
                    )
                    continue
                ready_waits.extend(x for x in state["waits"] if x["status"] == "resolved" and x["wait_id"] not in seen)
                settled_non_resolved.extend(
                    x for x in state["waits"] if x["status"] in ("cancelled", "expired") and x["wait_id"] not in seen
                )
                if state.get("mode") == "any":
                    for sib in state["waits"]:
                        if sib["status"] in ("pending", "escalated"):
                            siblings_to_supersede.append((sib, gid))
            else:
                if w["status"] in ("pending", "escalated"):
                    all_ready = False
                    break
                if w["status"] == "resolved" and w["wait_id"] not in seen:
                    ready_waits.append(w)
                elif w["status"] in ("cancelled", "expired") and w["wait_id"] not in seen:
                    settled_non_resolved.append(w)

        if not all_ready:
            continue
        if not ready_waits and not settled_non_resolved:
            continue

        # Drift check before resuming (do not resume if worktree HEAD drifted off branch).
        code = _head_code(row)
        if code:
            out.setdefault("held_messages", []).append({"run_id": run_id, "code": code, "reason": "external_wait_drift"})
            continue

        superseded_sibling_ids: list[str] = []
        for sib, gid in siblings_to_supersede:
            if store.transition_external_wait(
                sib["wait_id"], ["pending", "escalated"], "cancelled",
                expected_version=sib["version"],
                resolved_summary=f"superseded by satisfied fan_in_mode='any' group {gid}",
            ):
                superseded_sibling_ids.append(sib["wait_id"])
                esc_hitl_id = sib.get("escalated_hitl_id")
                if esc_hitl_id:
                    try:
                        hitl.close_item(sr, esc_hitl_id, reason="superseded", by="external_wait")
                    except Exception:  # noqa: BLE001 - best-effort cleanup after CAS transition
                        pass

        sections: list[str] = []
        if ready_waits:
            events_by_id: dict[str, dict] = {}
            for w in ready_waits:
                ev_id = w.get("resolved_event_id")
                if ev_id:
                    ev = store.get_external_event(ev_id)
                    if ev is not None:
                        events_by_id[ev_id] = ev
            sections.append(external_wait.render_resume_data(ready_waits, events_by_id))
        if settled_non_resolved:
            details = ", ".join(f"{w['wait_id']} ({w['status']})" for w in settled_non_resolved)
            sections.append(
                f"External waits closed without a reply: {details}. "
                "Proceed or decide next steps without waiting further on those waits."
            )
        resume_body = "\n\n".join(sections)

        resume_wait_ids = [
            *(w["wait_id"] for w in ready_waits),
            *(w["wait_id"] for w in settled_non_resolved),
            *superseded_sibling_ids,
        ]
        ap["answered_external_waits"] = [*seen, *resume_wait_ids]
        if _session(row):
            ap["resume"] = {
                "prompt_file": _prompt_file(sr, f"{run_id}-external", _resume_text(ap, resume_body)),
                "reason": "external_wait",
            }
        else:
            restart_prompt = _build_restart_prompt(
                sr, row, sa, ap, suffix="external-restart", extra_parts=[resume_body],
            )
            if not restart_prompt:
                restart_prompt = _prompt_file(
                    sr, f"{run_id}-external-restart", _resume_text(ap, RESUME_PREAMBLE, resume_body)
                )
            ap["resume"] = {
                "prompt_file": restart_prompt,
                "reason": "restart",
                "auto_continue": True,
            }
        ap.pop("processed", None)
        if store.transition(run_id, ["waiting"], "queued", wait_reason=None, start_args=sa,
                            exclude_custody=("abandoned", "releasing", "released")):
            out["answered"].append({"run_id": run_id, "external_waits": resume_wait_ids})
    return True


def _external_wait_timers(sr: Path, store: RunStore, now: dt.datetime, out: dict) -> None:
    """Process ExternalWait dual timers (`nudge_at` reminder + `deadline_at` Owner HITL)."""
    res = external_wait.check_timers(store, state_root=sr, now=now)
    if res["nudged"] or res["escalated"] or res["expired"] or res.get("errors"):
        out["external_wait_timers"] = res


def _external_wait_poll(
    sr: Path,
    store: RunStore,
    now: dt.datetime,
    out: dict,
    project_root: Path | str | Callable[[], Path | str | None] | None = None,
) -> None:
    """Poll enabled `wait_poller` plugins loaded via `core.workflow.plugins` for pending waits."""
    if not store.list_external_waits(status="pending", limit=1):
        return
    resolved_root: Path | None = None
    if callable(project_root):
        try:
            raw_root = project_root()
            resolved_root = Path(raw_root) if raw_root else None
        except Exception:  # noqa: BLE001 - optional when no project config exists
            resolved_root = None
    elif project_root:
        resolved_root = Path(project_root)
    plugin_roots, plugin_layers, layer_warnings = _plugin_roots_and_layers(sr, project_root=resolved_root)
    if layer_warnings:
        out.setdefault("warnings", []).extend(layer_warnings)
    res = external_wait.poll_adapters(
        store,
        plugin_roots=plugin_roots,
        plugin_layers=plugin_layers,
        state_root=sr,
        llm_judge=external_wait.default_llm_judge(sr),
        now=now,
    )
    if res["polled"] or res["errors"]:
        out["external_wait_poll"] = res


def _transient_retries(sr: Path, store: RunStore, cfg: dict, now: dt.datetime, out: dict) -> None:
    """Retry `manual` background/scheduled runs that failed with `transient_network` up to `resume.max_attempts`."""
    import quota_runs
    cap = int((cfg.get("resume") or {}).get("max_attempts", 3))
    for row in _rows(store, "manual"):
        if row.get("kind") not in ("background", "scheduled") or row.get("error_code") != "transient_network":
            continue
        sa = _sa(row)
        ap = _ap(sa)
        if ap.get("prep") or ap.get("processed") == "manual" or ap.get("custody") in ("abandoned", "releasing", "released") or quota_runs._quota_gate(sa):
            continue
        n = int(ap.get("transient_attempts", 0))
        if n >= cap:
            continue
        ap["transient_attempts"] = n + 1
        ap.pop("processed", None)
        backoff_min = min(60.0, float(2 ** n))
        resume_after = _iso(now + dt.timedelta(minutes=backoff_min))
        extra: dict[str, Any] = {}
        if not (row.get("session_id") or sa.get("session_id")):
            extra.update(host=None, pool=None, model=None, session_id=None)
        if store.transition(row["run_id"], ["manual"], "waiting", wait_reason="environment",
                            resume_after=resume_after, error_code="transient_network",
                            error_detail="transient_network", start_args=sa,
                            exclude_custody=("abandoned", "releasing", "released"), **extra):
            out["requeued"].append({"run_id": row["run_id"], "attempt": n + 1, "reason": "transient_network"})


def _interrupted(sr: Path, store: RunStore, items: _Items, cfg: dict, out: dict, sched_cfg: dict | None = None,
                 now: dt.datetime | None = None) -> bool:
    cap = int((cfg.get("resume") or {}).get("max_attempts", 3))
    if sched_cfg is None:
        try:
            import quota_runs
            sched_cfg = quota_runs.load_config()
        except Exception:  # noqa: BLE001 - without a scheduling config nothing is known about the pools
            sched_cfg = {}
    for row in _rows(store, "interrupted"):
        sa = _sa(row)
        ap = _ap(sa)
        if ap.get("diagnose"):
            continue  # diagnostician runs never crash-resume; _diagnose_finished escalates directly
        n = int(ap.get("crash_attempts", 0))
        code = "resume_attempts" if n >= cap else _head_code(row)
        if code:
            _escalate(store, items, row, code, out)
            continue
        msgs = _queued_messages(sr, row["run_id"])  # a hold does not apply: the attempt cap bounds this path
        # A resume that carries messages (an owner's answer among them) is never held: a rejected one would lose them.
        if not msgs and sched_cfg and quota_runs_hold(sr, sched_cfg, row, now or _utcnow()):  # unusable pool: no attempt
            out["held_resumes"].append({"run_id": row["run_id"]})
            continue
        ap["crash_attempts"] = n + 1
        # A row without a host still goes through the normal first-time pool selection on resume.
        restart = row["kind"] == "background" and row.get("host") is not None and not _session(row)
        if restart:
            # There is no conversation to carry the original task. A previous fresh start already
            # includes its preamble and any messages still in the inbox after a second crash.
            try:
                source = Path(sa["prompt_file"])
                task = source.read_text(encoding="utf-8") if source.is_file() and not source.is_symlink() else ""
            except (KeyError, TypeError, OSError, ValueError):
                task = ""
            if not task.strip() or not sa.get("cwd"):
                _escalate(store, items, row, "no_start_args", out)
                continue
            seen = set(ap.get("restart_messages", []))
            parts = [task] if "restart_messages" in ap else [RESUME_PREAMBLE, task]
            text = "\n\n".join([*parts, *(t for p, t in msgs if str(p) not in seen)])
        else:
            ap.pop("restart_attempt", None)  # a stale marker must not refund a crash resume
            text = _resume_text(ap, RESUME_PREAMBLE, *(t for _p, t in msgs))
        ap.pop("hold_messages", None)
        ap["resume"] = {"prompt_file": _prompt_file(sr, f"{row['run_id']}-resume{n + 1}", text),
                        "reason": "restart" if restart else "crash",
                        **({"messages": [str(p) for p, _t in msgs]} if msgs else {})}
        ap.pop("processed", None)
        if store.transition(row["run_id"], ["interrupted"], "queued", start_args=sa):
            out["requeued"].append({"run_id": row["run_id"], "attempt": n + 1})
    return True


def quota_runs_hold(sr: Path, sched_cfg: dict, row: dict, now: dt.datetime) -> str | None:
    import quota_runs
    try:
        return quota_runs.environment_hold(sr, sched_cfg, row, now)
    except Exception:  # noqa: BLE001 - a failing check never stops a resume
        return None


def _inbox(sr: Path, run_id: str) -> Path:
    return wake.inbox_dir(sr, run_id)


def _queued_messages(sr: Path, run_id: str) -> list[tuple[Path, str]]:
    """The message files waiting for `run_id`, oldest first (unreadable ones are skipped)."""
    try:
        return wake.queued_inbox_messages(sr, run_id)
    except OSError:
        return []


ANSWER_FILE = "answer-"  # inbox files with the owner's answers to a question; `run send` names its own


def _agent_ran(row: dict) -> bool:
    """The last launch got as far as the agent: the launcher records its own pid first, then the agent's."""
    return bool(row.get("pid")) and row["pid"] != (_ap(_sa(row)).get("launcher") or {}).get("pid")


def _delivered(row: dict, outcome: dict) -> bool:
    """The last resume's messages reached the run: its agent ran, and did not end in a host error without
    leaving a result (it may have failed before it read the prompt)."""
    failed = outcome["error"] or row.get("error_code") in ("runner", *run_outcome.CONFIG_ERRORS)
    return _agent_ran(row) and not (row["status"] == "manual" and failed and not outcome["structured"])


def _has_undelivered_answer(sr: Path, row: dict, outcome: dict | None = None) -> bool:
    """True when an owner answer file is queued in the run's inbox and has not been delivered."""
    answers = [p for p, _t in _queued_messages(sr, row["run_id"]) if p.name.startswith(ANSWER_FILE)]
    if not answers:
        return False
    out = (
        outcome
        if isinstance(outcome, dict) and "error" in outcome and "structured" in outcome
        else _outcome(sr, row)
    )
    sent = _ap(_sa(row)).get("delivering") or [] if _delivered(row, out) else []
    return any(str(p) not in sent for p in answers)


def _latest_h6_unconsumed(sr: Path, row: dict, answer: str) -> dict | None:
    """Return an unconsumed H6 answer matching `answer` for the run's latest question without side effects."""
    asked = _h6_items(sr)
    item = next((asked[i] for i in reversed(_ap(_sa(row)).get("items") or []) if i in asked), None)
    if item is None or item.get("answer") != answer or item.get("consumed"):
        return None
    return item


def _pending_h6_answer(sr: Path, row: dict) -> dict | None:
    """Return an unconsumed `answer and continue` for the run's latest question without side effects."""
    return _latest_h6_unconsumed(sr, row, run_outcome.ANSWER_AND_CONTINUE)


def _prepare_existing_branch_ref(
    clone: str | Path,
    repo: str | Path,
    branch: str,
) -> tuple[str | None, str | None]:
    """Fetch `repo`'s existing `refs/heads/<branch>` into `refs/loome/existing-branch` inside a remoteless clone.

    Returns `(have_sha, None)` on success, or `(None, error_reason)` on failure (fails closed)."""
    if not (clone and repo and branch and Path(clone).is_dir() and Path(repo).is_dir()):
        return None, "existing_branch_missing_target"
    have = _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}")
    if have is None or have.returncode != 0 or not have.stdout.strip():
        return None, "existing_branch_missing_ref"
    have_sha = have.stdout.strip()
    got = _git(
        clone,
        "fetch",
        "--quiet",
        "--no-tags",
        "--no-recurse-submodules",
        str(repo),
        f"+refs/heads/{branch}:{EXISTING_BRANCH_REF}",
        timeout=120,
    )
    if got is None or got.returncode != 0:
        return None, "existing_branch_fetch_failed"
    check_ref = _git(clone, "rev-parse", "--verify", "-q", f"{EXISTING_BRANCH_REF}^{{commit}}")
    if check_ref is None or check_ref.returncode != 0 or check_ref.stdout.strip() != have_sha:
        _git(clone, "update-ref", "-d", EXISTING_BRANCH_REF)
        return None, "existing_branch_verify_failed"
    remotes = _git(clone, "for-each-ref", "--format=%(refname)", "refs/remotes")
    if remotes is None or remotes.returncode != 0 or remotes.stdout.strip():
        _git(clone, "update-ref", "-d", EXISTING_BRANCH_REF)
        return None, "existing_branch_created_remotes"
    return have_sha, None


def _resolve_branch_exists_prompt(branch: str, have_shas: dict[str, str], answer_text: str | None = None) -> str:
    shas = ", ".join(f"{Path(r).name}:{s[:12]}" for r, s in have_shas.items())
    lines = [
        f"The owner answered `{RESOLVE_AND_MERGE}` for `branch_exists` on `{branch}`.",
        f"The repository's existing branch has been fetched into this remoteless worktree as `{EXISTING_BRANCH_REF}` ({shas}).",
        f"Compare `HEAD` vs `{EXISTING_BRANCH_REF}`, integrate and reconcile both sides preserving the superset "
        "of intended changes, re-run the affected tests to verify they pass, commit cleanly on this branch, "
        "and return `left: []` so the run flows into verification/review.",
        "Rules stay the same: do NOT run `git fetch`, do NOT add git remotes, do NOT create `refs/remotes/*`, "
        "and do NOT push, merge, deploy, or send anything outside this worktree.",
    ]
    note = (answer_text or "").strip()
    if note:
        lines.append(f"Owner note: {note}")
    return "\n".join(lines)


def _take_answer(sr: Path, row: dict) -> dict | None:
    """Put an unconsumed `answer and continue` to the run's latest question into its inbox. The file is named
    by the question, so doing it again writes the same one. The caller marks the item consumed."""
    item = _pending_h6_answer(sr, row)
    if item is None:
        return None
    _write_private(_inbox(sr, row["run_id"]) / f"{ANSWER_FILE}{item['id']}.msg", run_outcome.answer_message(item))
    return item


def _is_h4_hitl_item(item: dict) -> bool:
    """True for H4 acceptance items (including legacy ones without explicit `gate='H4'`).

    Intentionally includes hard-gate H4 items (unlike `acceptance.is_h4_item`) so reconcilers
    can inspect and exclude protected runs via `_is_protected_h4`."""
    gate = item.get("gate")
    if gate == "H4":
        return True
    return not gate and item.get("hitl_type") == "acceptance_release"


def _unconsumed_h4_reworks_for_run(sr: Path, run_id: str) -> list[dict]:
    """Return closed, unconsumed non-protected H4 items answered `rework` for `run_id` (oldest first)."""
    out = [
        i for i in hitl.list_items(sr, status="closed")
        if _is_h4_hitl_item(i)
        and not _is_protected_h4(i)
        and i.get("answer") == "rework"
        and not i.get("consumed")
        and (i.get("origin") or {}).get("kind") == "run"
        and (i.get("origin") or {}).get("run_id") == run_id
    ]
    out.sort(key=lambda i: (i.get("updated_at") or "", i.get("created_at") or "", i["id"]))
    return out


def _has_pending_h4_rework(sr: Path, row: dict) -> bool:
    """True when `row` has an unconsumed H4 `rework` answer that has not opted out of auto-rework."""
    items = _unconsumed_h4_reworks_for_run(sr, row["run_id"])
    if items:
        latest = items[-1]
        rw_meta = (latest.get("answer_meta") or {}).get("rework_requested")
        if isinstance(rw_meta, dict) and rw_meta.get("auto_rework") is False:
            return False
        return True
    rw_ap = _ap(_sa(row)).get("rework_requested")
    return isinstance(rw_ap, dict) and rw_ap.get("auto_rework", True) is not False


def _recreate_branch_workspace(
    sr: Path,
    row: dict,
    sa: dict,
    ap: dict,
    targets: list[dict],
    *,
    tag: str = "rw",
) -> tuple[str, list[dict]] | None:
    """Recreate a clean, remoteless clone workspace from existing local branch ref(s) in target repo(s).

    Records `brought_back_shas` for each target so subsequent commits or rebases bring back cleanly
    without false `branch_exists` conflicts. Returns `(worktree_path, cloned_entries)` or `None`.
    """
    if not targets:
        return None
    resolved_targets: list[tuple[dict, str]] = []
    for t in targets:
        repo = t.get("repo")
        branch = t.get("branch") or row.get("branch")
        if not (repo and branch and Path(repo).is_dir()):
            return None
        if not is_safe_branch_name(str(branch)) or str(branch) == "main":
            return None
        tip_sha = _branch_head_sha(repo, branch)
        if not tip_sha:
            return None
        resolved_targets.append(({**t, "repo": str(repo), "branch": str(branch)}, tip_sha))

    wt_root = ensure_worktrees_dir(sr)
    item = ap.get("item") if isinstance(ap.get("item"), dict) else {}
    key = _slug(str(item.get("alias") or item.get("id") or row.get("work_item_ref") or row["run_id"]))
    suffix = uuid.uuid4().hex[:6]

    def _checkout_target(repo_path: Path, clone_dir: Path, branch: str, tip_sha: str) -> bool:
        _clone_local_no_hardlinks(repo_path, clone_dir)
        _git(clone_dir, "remote", "remove", "origin")
        made = _git(clone_dir, "checkout", "-q", "-B", branch, tip_sha, timeout=300)
        if made is None or made.returncode != 0:
            return False
        remotes = _git(clone_dir, "for-each-ref", "--format=%(refname)", "refs/remotes")
        if remotes is None or remotes.returncode != 0 or remotes.stdout.strip():
            return False
        _ignore_result(clone_dir)
        return True

    def _resolve_entry_base(repo_path: Path, target: dict, tip_sha: str) -> str:
        existing_base = target.get("base") or ap.get("base")
        if isinstance(existing_base, str) and existing_base.strip():
            chk = _git(repo_path, "cat-file", "-e", f"{existing_base.strip()}^{{commit}}")
            if chk is not None and chk.returncode == 0:
                return existing_base.strip()
        base_branch = str(target.get("base_branch") or ap.get("base_branch") or "main").strip() or "main"
        for cand in (f"refs/heads/{base_branch}", "refs/heads/main", "refs/heads/master"):
            mb = _git(repo_path, "merge-base", cand, tip_sha)
            if mb is not None and mb.returncode == 0 and mb.stdout.strip():
                return mb.stdout.strip()
        return tip_sha

    if len(resolved_targets) == 1:
        target, tip_sha = resolved_targets[0]
        repo_path = Path(target["repo"])
        repo_label = target.get("name") or repo_path.name or "repo"
        wt_dir = wt_root / f"{_slug(str(repo_label))}-{key}-{tag}-{suffix}"
        try:
            if not _checkout_target(repo_path, wt_dir, target["branch"], tip_sha):
                shutil.rmtree(wt_dir, ignore_errors=True)
                return None
            dir_id = _directory_id(wt_dir)
            if not dir_id:
                shutil.rmtree(wt_dir, ignore_errors=True)
                return None
        except Exception:  # noqa: BLE001
            shutil.rmtree(wt_dir, ignore_errors=True)
            return None
        base_sha = _resolve_entry_base(repo_path, target, tip_sha)
        cloned_entry = {
            "name": target.get("name") or repo_path.name,
            "repo": str(repo_path),
            "clone": str(wt_dir),
            "branch": target["branch"],
            "base": base_sha,
            **({"base_branch": target["base_branch"]} if target.get("base_branch") else {}),
        }
        sa["cwd"] = str(wt_dir)
        sa["directory_id"] = dir_id
        sa["write_access"] = True
        sa["dev_run"] = True
        sa.setdefault("task_type", "implement")
        sa.setdefault("timeout", DEV_TIMEOUT)
        ap["repo"] = str(repo_path)
        ap["clone"] = str(wt_dir)
        ap["base"] = base_sha
        if target.get("base_branch"):
            ap["base_branch"] = target["base_branch"]
        if isinstance(ap.get("repos"), list):
            ap["repos"] = [cloned_entry]
        _record_brought_back(ap, str(repo_path), tip_sha, clone_sha=tip_sha)
        return str(wt_dir), [cloned_entry]

    wt_dir = wt_root / f"multi-{key}-{tag}-{suffix}"
    wt_dir.mkdir(parents=True, exist_ok=True)
    cloned_entries: list[dict] = []
    used_slugs: set[str] = set()
    try:
        for target, tip_sha in resolved_targets:
            repo_path = Path(target["repo"])
            repo_label = str(target.get("name") or repo_path.name or "repo")
            clone_dir = wt_dir / _unique_slug(repo_label, used_slugs)
            if not _checkout_target(repo_path, clone_dir, target["branch"], tip_sha):
                raise AutopilotError("branch checkout failed", "clone_failed")
            base_sha = _resolve_entry_base(repo_path, target, tip_sha)
            cloned_entries.append({
                "name": repo_label,
                "repo": str(repo_path),
                "clone": str(clone_dir),
                "branch": target["branch"],
                "base": base_sha,
                **({"base_branch": target["base_branch"]} if target.get("base_branch") else {}),
            })
            _record_brought_back(ap, str(repo_path), tip_sha, clone_sha=tip_sha)
        dir_id = _directory_id(wt_dir)
        if not dir_id:
            raise AutopilotError("cannot identify recreated worktree", "head_unreadable")
    except Exception:  # noqa: BLE001
        shutil.rmtree(wt_dir, ignore_errors=True)
        return None
    sa["cwd"] = str(wt_dir)
    sa["directory_id"] = dir_id
    sa["write_access"] = True
    sa["dev_run"] = True
    sa.setdefault("task_type", "implement")
    sa.setdefault("timeout", DEV_TIMEOUT)
    ap["repos"] = cloned_entries
    ap.pop("repo", None)
    ap.pop("clone", None)
    return str(wt_dir), cloned_entries


def _ensure_branch_workspace(
    sr: Path,
    row: dict,
    sa: dict,
    ap: dict,
    targets: list[dict],
    *,
    tag: str = "rw",
) -> tuple[str, list[dict], bool] | None:
    """Reuse an intact, clean, remoteless, up-to-date worktree matching `targets`, or recreate from branch."""
    if _head_code(row) is None:
        existing_entries = _repo_entries(row, ap)
        expected_pairs = {
            (str(Path(t["repo"]).resolve()), str(t.get("branch") or row.get("branch") or ""))
            for t in targets
            if t.get("repo") and (t.get("branch") or row.get("branch"))
        }
        actual_pairs = {
            (str(Path(e["repo"]).resolve()), str(e.get("branch") or ""))
            for e in existing_entries
            if e.get("repo") and e.get("branch")
        }
        if existing_entries and len(existing_entries) == len(targets) and actual_pairs == expected_pairs:
            all_synced = True
            for e in existing_entries:
                repo_p, clone_p, br = e.get("repo"), e.get("clone"), e.get("branch")
                if not (repo_p and clone_p and br and Path(clone_p).is_dir()):
                    all_synced = False
                    break
                repo_tip = _branch_head_sha(repo_p, br)
                clone_head = _git(clone_p, "rev-parse", "HEAD")
                clone_status = _git(clone_p, "status", "--porcelain")
                clone_remotes = _git(clone_p, "for-each-ref", "--format=%(refname)", "refs/remotes")
                if (
                    not repo_tip
                    or clone_head is None or clone_head.returncode != 0 or clone_head.stdout.strip() != repo_tip
                    or clone_status is None or clone_status.returncode != 0 or bool(clone_status.stdout.strip())
                    or clone_remotes is None or clone_remotes.returncode != 0 or bool(clone_remotes.stdout.strip())
                ):
                    all_synced = False
                    break
            if all_synced:
                for e in existing_entries:
                    tip = _branch_head_sha(e["repo"], e["branch"])
                    if tip:
                        _record_brought_back(ap, str(e["repo"]), tip, clone_sha=tip)
                wt_str = str(row["worktree"])
                cur_cwd = sa.get("cwd")
                cwd_matches = False
                if isinstance(cur_cwd, str) and cur_cwd:
                    try:
                        cwd_matches = Path(cur_cwd).samefile(wt_str)
                    except OSError:
                        cwd_matches = False
                if not cwd_matches:
                    sa["cwd"] = wt_str
                    sa.pop("directory_id", None)
                return wt_str, existing_entries, False
    recreated = _recreate_branch_workspace(sr, row, sa, ap, targets, tag=tag)
    if recreated is None:
        return None
    wt_path, entries = recreated
    return wt_path, entries, True


def _original_task_prompt(sa: dict, ap: dict, row: dict) -> str:
    """Recover the original task prompt from disk, or synthesize a structured brief from `ap['item']`."""
    for key_path in (ap.get("orig_prompt_file"), sa.get("prompt_file")):
        if not key_path:
            continue
        try:
            pf = Path(key_path)
            if pf.is_file() and not pf.is_symlink():
                content = pf.read_text(encoding="utf-8").strip()
                if content:
                    return content
        except (OSError, TypeError, ValueError):
            continue
    item = ap.get("item") if isinstance(ap.get("item"), dict) else {}
    ref = str(item.get("alias") or item.get("id") or row.get("work_item_ref") or row["run_id"])
    item_type = _item_type(item) or "work"
    title = str(item.get("title") or ref)
    summary = f"Summary: {item['summary']}\n" if item.get("summary") else ""
    return BACKGROUND_PROMPT.format(ref=ref, type=item_type, title=title, summary=summary)


def _format_must_fix_items(must_fix_items: list[dict[str, str]]) -> str:
    lines: list[str] = []
    for item in must_fix_items[:20]:
        if not isinstance(item, dict):
            continue
        loc = str(item.get("location") or "").strip()[:200]
        issue = str(item.get("issue") or "").strip()[:600]
        if loc or issue:
            lines.append(f"- {loc}: {issue}" if loc else f"- {issue}")
    text = "\n".join(lines)
    return hitl.redact(text, AUTO_CONTINUE_MAX_DETAIL) if text else ""


def _h4_rework_prompt(
    rework_payload: dict,
    must_fix_items: list[dict[str, str]],
    *,
    failure_code: str | None = None,
    review_path: str | None = None,
) -> str:
    """Build the structured worker prompt for an H4 `rework` continuation."""
    lines = [
        "Owner requested rework on H4 acceptance (`rework_requested`).",
        "Address every item below on the existing branch, run the relevant tests to verify, "
        "commit your changes locally, and finish cleanly with `left: []`.",
    ]
    if failure_code == "rebase_conflict":
        lines.extend([
            "",
            "The branch also needs a clean rebase onto the latest base branch (`refs/loome/rebase-base` has been prepared).",
            "Run `git rebase refs/loome/rebase-base` directly inside this worktree (do NOT run `git fetch`, "
            "do NOT add git remotes, and do NOT create `refs/remotes/*`), resolve conflicts preserving both sides' intent, "
            "and verify tests pass.",
        ])
    answer_text = hitl.redact(str(rework_payload.get("answer_text") or "").strip(), AUTO_CONTINUE_MAX_DETAIL)
    if answer_text:
        lines.extend(["", "Owner rework instructions:", answer_text])
    findings_text = _format_must_fix_items(must_fix_items)
    if findings_text:
        lines.extend(["", "Structured review must-fix items:", findings_text])
    if review_path:
        lines.extend(["", f"Review record: {review_path}"])
    lines.extend([
        "",
        "Rules stay the same: do not push, merge, deploy, or send anything outside this worktree.",
    ])
    return "\n".join(lines)


def _answered_h4_rework(
    sr: Path,
    store: RunStore,
    cfg: dict | None,
    out: dict,
    now: dt.datetime,
    resolve_repo: Callable[[str], Path | None] | None = None,
    run_ids: list[str] | set[str] | None = None,
) -> bool:
    """Consume H4 `rework` answers (`rework_requested`) by recreating a clean worktree from the
    existing branch if needed, injecting structured feedback + review must-fix items, and queueing
    the rework run so it flows back through tests, independent review, and `self-apply`."""
    allowed_ids = set(run_ids) if run_ids is not None else None
    by_run: dict[str, list[dict]] = {}
    for item in hitl.list_items(sr, status="closed"):
        if (
            not _is_h4_hitl_item(item)
            or _is_protected_h4(item)
            or item.get("answer") != "rework"
            or item.get("consumed")
        ):
            continue
        origin = item.get("origin") or {}
        if origin.get("kind") != "run" or not origin.get("run_id"):
            continue
        rid = str(origin["run_id"])
        if allowed_ids is not None and rid not in allowed_ids:
            continue
        by_run.setdefault(rid, []).append(item)

    # Also catch any run carrying an explicit structured `rework_requested` state on the row itself.
    for st in ("ready", "done"):
        for row in _target_rows(store, st, run_ids):
            rw_ap = _ap(_sa(row)).get("rework_requested")
            if isinstance(rw_ap, dict) and row["run_id"] not in by_run:
                rw_hid = rw_ap.get("hitl_id")
                if rw_hid:
                    try:
                        if _is_protected_h4(hitl.get(sr, str(rw_hid))):
                            continue
                    except hitl.HitlError:
                        pass
                by_run[row["run_id"]] = []

    excluded_custody = ("abandoned", "releasing", "released", "stopped")
    for rid, h4_list in by_run.items():
        h4_list.sort(key=lambda i: (i.get("updated_at") or "", i.get("created_at") or "", i["id"]))
        latest_h4 = h4_list[-1] if h4_list else None
        row = store.get_run(rid)
        if row is None:
            continue
        sa = _sa(row)
        ap = _ap(sa)
        if row.get("status") not in ("ready", "done"):
            continue
        if ap.get("custody") in excluded_custody or ap.get("self_apply_pending") or _effective_liveness(row) != "exited":
            continue

        rw_from_meta = (
            (latest_h4.get("answer_meta") or {}).get("rework_requested")
            if isinstance(latest_h4, dict) else None
        )
        rw_from_ap = ap.get("rework_requested")
        rw_payload = dict(
            rw_from_meta if isinstance(rw_from_meta, dict)
            else (rw_from_ap if isinstance(rw_from_ap, dict) else {})
        )
        if latest_h4 is not None and not rw_payload.get("answer_text"):
            rw_payload["answer_text"] = str(latest_h4.get("answer_text") or "").strip()
        if latest_h4 is not None and not rw_payload.get("hitl_id"):
            rw_payload["hitl_id"] = latest_h4["id"]

        # Honor explicit opt-out (`--no-auto-rework`): mark consumed without queueing a rework run.
        if rw_payload.get("auto_rework") is False:
            if isinstance(ap.get("rework_requested"), dict):
                next_sa = copy.deepcopy(sa)
                _ap(next_sa).pop("rework_requested", None)
                store.set_fields_if_custody_not(rid, row["status"], excluded_custody, start_args=next_sa)
            for h in h4_list:
                hitl.mark_consumed(sr, h["id"])
            out.setdefault("rework_skipped", []).append({
                "run_id": rid,
                "hitl_id": latest_h4["id"] if latest_h4 else None,
                "reason": "opt_out",
            })
            continue

        targets = _h4_target_entries(row, ap, resolve_repo=resolve_repo)
        if not targets:
            if _is_plain_workspace(row, ap) or resolve_repo is not None:
                if isinstance(ap.get("rework_requested"), dict):
                    next_sa_clr = copy.deepcopy(sa)
                    _ap(next_sa_clr).pop("rework_requested", None)
                    store.set_fields_if_custody_not(rid, row["status"], excluded_custody, start_args=next_sa_clr)
                for h in h4_list:
                    hitl.mark_consumed(sr, h["id"])
                try:
                    hitl.record_ops_recovery(
                        sr,
                        code="rework_no_target",
                        title=f"H4 rework skipped: no target repo/branch for {row.get('work_item_ref') or rid}",
                        detail="Run has no resolvable target repository or branch (e.g. plain workspace).",
                        source="h4_rework",
                        action="manual_recovery",
                        work_item_id=row.get("work_item_ref"),
                        run_id=rid,
                        now=now,
                    )
                except Exception:  # noqa: BLE001
                    pass
                out.setdefault("rework_skipped", []).append({
                    "run_id": rid,
                    "hitl_id": latest_h4["id"] if latest_h4 else None,
                    "reason": "no_target",
                })
            out["warnings"].append(f"{rid}: h4 rework skipped (no target repository/branch)")
            continue
        if _all_branches_merged_into_base(targets):
            if isinstance(ap.get("rework_requested"), dict):
                next_sa = copy.deepcopy(sa)
                _ap(next_sa).pop("rework_requested", None)
                store.set_fields_if_custody_not(rid, row["status"], excluded_custody, start_args=next_sa)
            for h in h4_list:
                hitl.mark_consumed(sr, h["id"])
            out.setdefault("rework_skipped", []).append({
                "run_id": rid,
                "hitl_id": latest_h4["id"] if latest_h4 else None,
                "reason": "already_merged",
            })
            continue
        if not all(_branch_head_sha(t.get("repo"), t.get("branch")) is not None for t in targets):
            if isinstance(ap.get("rework_requested"), dict):
                next_sa_clr = copy.deepcopy(sa)
                _ap(next_sa_clr).pop("rework_requested", None)
                store.set_fields_if_custody_not(rid, row["status"], excluded_custody, start_args=next_sa_clr)
            for h in h4_list:
                hitl.mark_consumed(sr, h["id"])
            try:
                hitl.record_ops_recovery(
                    sr,
                    code="rework_branch_missing",
                    title=f"H4 rework skipped: branch missing for {row.get('work_item_ref') or rid}",
                    detail="One or more target branches no longer exist in their repository.",
                    source="h4_rework",
                    action="manual_recovery",
                    work_item_id=row.get("work_item_ref"),
                    run_id=rid,
                    now=now,
                )
            except Exception:  # noqa: BLE001
                pass
            out.setdefault("rework_skipped", []).append({
                "run_id": rid,
                "hitl_id": latest_h4["id"] if latest_h4 else None,
                "reason": "branch_missing",
            })
            out["warnings"].append(f"{rid}: h4 rework skipped (branch missing in target repository)")
            continue

        next_sa = copy.deepcopy(sa)
        next_ap = _ap(next_sa)
        ensured = _ensure_branch_workspace(sr, row, next_sa, next_ap, targets, tag="rw")
        if ensured is None:
            out["warnings"].append(f"{rid}: h4 rework failed to prepare workspace from branch")
            continue
        new_wt, cloned_entries, recreated = ensured

        failure_code = _h4_failure_code(latest_h4) if latest_h4 is not None else None
        if failure_code == "rebase_conflict":
            rebase_err: str | None = None
            for entry in cloned_entries:
                rebase_err = _prepare_rebase_base_ref(
                    entry["clone"],
                    entry["repo"],
                    base_branch=str(entry.get("base_branch") or next_ap.get("base_branch") or "").strip(),
                )
                if rebase_err is not None:
                    break
            if rebase_err is not None:
                if recreated and _inside(sr, new_wt):
                    shutil.rmtree(new_wt, ignore_errors=True)
                out["warnings"].append(f"{rid}: h4 rework rebase base prep failed ({rebase_err})")
                continue
            next_ap["last_continue_reason"] = "rebase_conflict"
            next_ap["allow_rebase_update"] = True

        review_path = rw_payload.get("review_path") or ap.get("review")
        if not review_path and isinstance(ap.get("reviews"), list) and ap["reviews"]:
            review_path = ap["reviews"][-1]
        raw_mf = rw_payload.get("must_fix")
        must_fix_items = (
            [m for m in raw_mf if isinstance(m, dict)]
            if isinstance(raw_mf, list) and raw_mf
            else read_review_must_fix_items(sr, review_path)
        )
        rework_body = _h4_rework_prompt(
            rw_payload, must_fix_items, failure_code=failure_code, review_path=review_path,
        )
        use_resume = (not recreated) and bool(_session(row))
        if use_resume:
            prompt_text = _resume_text(next_ap, rework_body)
            resume_reason = "h4_rework"
            new_session_id = row.get("session_id")
        else:
            orig_task = _original_task_prompt(sa, ap, row)
            if sa.get("prompt_file") and "orig_prompt_file" not in next_ap:
                next_ap["orig_prompt_file"] = sa["prompt_file"]
            prompt_text = _resume_text(next_ap, RESUME_PREAMBLE, orig_task, rework_body)
            resume_reason = "restart"
            new_session_id = None
            next_sa.pop("session_id", None)

        rework_num = int(ap.get("rework_count") or 0) + 1
        prompt_path = _prompt_file(sr, f"{rid}-rework{rework_num}", prompt_text)
        next_sa["sandbox"] = bool((cfg or {}).get("sandbox", False))
        next_ap["rework_count"] = rework_num
        next_ap["last_rework"] = {
            "hitl_id": latest_h4["id"] if latest_h4 else None,
            "at": _iso(now),
            "must_fix_count": len(must_fix_items),
            "worktree_recreated": recreated,
        }
        next_ap["resume"] = {
            "prompt_file": prompt_path,
            "reason": resume_reason,
            **({"auto_continue": True} if resume_reason == "restart" else {}),
        }
        for stale_key in (
            "processed", "accepted", "pre_review", "review", "reviews", "safety_paths", "auto_accept",
            "auto_continue_attempts", "auto_continue_stopped", "auto_continue_blocked_reason",
            "auto_continue_not_resumable", "auto_continue_history", "h4_recovery_requeued",
            "cleaned", "save", "hold_messages", "denials_gate_raised", "rework_requested",
            "reconciler_attempts",
        ):
            next_ap.pop(stale_key, None)

        transitioned = store.transition(
            rid,
            [row["status"]],
            "queued",
            worktree=new_wt,
            session_id=new_session_id,
            error_code=None,
            error_detail=None,
            wait_reason=None,
            resume_after=None,
            start_args=next_sa,
            exclude_custody=excluded_custody,
        )
        if not transitioned:
            if recreated and _inside(sr, new_wt):
                shutil.rmtree(new_wt, ignore_errors=True)
            continue

        for h in h4_list:
            hitl.mark_consumed(sr, h["id"])
        wake.drop(sr, f"h4-rework-{rid}")
        _log(
            sr, "h4_rework_queued", run_id=rid,
            hitl_id=latest_h4["id"] if latest_h4 else None,
            worktree_recreated=recreated, must_fix_count=len(must_fix_items),
        )
        out["requeued"].append({
            "run_id": rid,
            "reason": "h4_rework",
            "hitl_id": latest_h4["id"] if latest_h4 else None,
            "worktree_recreated": recreated,
        })
        if h4_list:
            out["answered"].append({"run_id": rid, "items": [h["id"] for h in h4_list]})
    return True


def _h6_items(sr: Path) -> dict[str, dict]:
    return {i["id"]: i for i in hitl.list_items(sr, status=None) if i.get("gate") == "H6"}


def _answered_questions(sr: Path, store: RunStore, items: _Items, out: dict,
                        run_ids: list[str] | set[str] | None = None) -> bool:
    """`answer and continue` on a manual run's question -> one inbox message with the answers, which
    `_messages` turns into the resume. A run that cannot be resumed now gets a new question saying why, and
    the message is held for `run retry`. An answer that came in while the run was being started again
    waits in the inbox for its next stop."""
    for status in ("queued", "running", "interrupted"):
        for row in _target_rows(store, status, run_ids):
            item = _take_answer(sr, row)
            if item:
                hitl.mark_consumed(sr, item["id"])
    for row in _target_rows(store, "manual", run_ids):
        sa = _sa(row)
        ap = _ap(sa)
        resolve_item = _latest_h6_unconsumed(sr, row, RESOLVE_AND_MERGE)
        if resolve_item is not None:
            excluded_custody = ("abandoned", "releasing", "released", "stopped")
            if ap.get("custody") in excluded_custody:
                continue
            hcode = _head_code(row)
            if hcode or _effective_liveness(row) != "exited":
                again_code = hcode or "process_not_exited"
                again = items.h6(row, again_code)
                if again.get("channel") != "ops_recovery":
                    ap["items"], ap["outcome"] = [*ap["items"], again["id"]], again["outcome"]
                ap["hold_messages"] = True
                store.set_fields_if_custody_not(
                    row["run_id"], "manual", excluded_custody,
                    start_args=sa, error_code=again_code, error_detail=again_code,
                )
                out["manual"].append({"run_id": row["run_id"], "code": again_code})
                hitl.mark_consumed(sr, resolve_item["id"])
                continue
            use_resume = bool(_session(row))
            orig_task = ""
            if not use_resume:
                orig_prompt_path = ap.get("orig_prompt_file") or sa.get("prompt_file")
                try:
                    pfile = Path(orig_prompt_path) if orig_prompt_path else None
                    orig_task = pfile.read_text(encoding="utf-8") if pfile and pfile.is_file() and not pfile.is_symlink() else ""
                except (OSError, ValueError):
                    orig_task = ""
                if not orig_task.strip():
                    fail_code = "missing_prompt_file"
                    again = items.h6(row, fail_code)
                    if again.get("channel") != "ops_recovery":
                        ap["items"], ap["outcome"] = [*ap.get("items", []), again["id"]], again["outcome"]
                    ap["hold_messages"] = True
                    out["warnings"].append(f"{row['run_id']}: {RESOLVE_AND_MERGE} missing session and prompt file; keeping folder")
                    out["manual"].append({"run_id": row["run_id"], "code": fail_code})
                    store.set_fields_if_custody_not(
                        row["run_id"], "manual", excluded_custody,
                        start_args=sa, error_code=fail_code, error_detail=fail_code,
                    )
                    hitl.mark_consumed(sr, resolve_item["id"])
                    continue
                try:
                    cwd_val, wt_val = sa.get("cwd"), row.get("worktree")
                    same_dir = bool(cwd_val and wt_val and Path(cwd_val).samefile(wt_val))
                except (TypeError, OSError, ValueError):
                    same_dir = False
                if not same_dir:
                    fail_code = "cwd_mismatch"
                    again = items.h6(row, fail_code)
                    if again.get("channel") != "ops_recovery":
                        ap["items"], ap["outcome"] = [*ap.get("items", []), again["id"]], again["outcome"]
                    ap["hold_messages"] = True
                    out["warnings"].append(f"{row['run_id']}: {RESOLVE_AND_MERGE} cwd does not match worktree; keeping folder")
                    out["manual"].append({"run_id": row["run_id"], "code": fail_code})
                    store.set_fields_if_custody_not(
                        row["run_id"], "manual", excluded_custody,
                        start_args=sa, error_code=fail_code, error_detail=fail_code,
                    )
                    hitl.mark_consumed(sr, resolve_item["id"])
                    continue
            entries = _repo_entries(row, ap)
            have_shas: dict[str, str] = {}
            fetched_clones: list[str | Path] = []
            fetch_err: str | None = None
            for entry in entries:
                repo, clone, branch = entry.get("repo"), entry.get("clone"), entry.get("branch")
                if not (repo and clone and branch):
                    fetch_err = "existing_branch_missing_target"
                    break
                have_chk = _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}")
                if have_chk is None or have_chk.returncode != 0:
                    continue
                have_sha, err = _prepare_existing_branch_ref(clone, repo, branch)
                if err is not None or not have_sha:
                    fetch_err = err or "existing_branch_fetch_failed"
                    break
                have_shas[str(repo)] = have_sha
                fetched_clones.append(clone)
            if fetch_err is not None or not have_shas:
                for cpath in fetched_clones:
                    _git(cpath, "update-ref", "-d", EXISTING_BRANCH_REF)
                fail_code = fetch_err or "existing_branch_missing_ref"
                _log(sr, "resolve_branch_exists_failed", run_id=row["run_id"], reason=fail_code)
                again = items.h6(row, fail_code)
                if again.get("channel") != "ops_recovery":
                    ap["items"], ap["outcome"] = [*ap.get("items", []), again["id"]], again["outcome"]
                ap["hold_messages"] = True
                out["warnings"].append(f"{row['run_id']}: {RESOLVE_AND_MERGE} failed ({fail_code}); keeping folder")
                out["manual"].append({"run_id": row["run_id"], "code": fail_code})
                store.set_fields_if_custody_not(
                    row["run_id"], "manual", excluded_custody,
                    start_args=sa, error_code=fail_code, error_detail=fail_code,
                )
                hitl.mark_consumed(sr, resolve_item["id"])
                continue
            next_sa = copy.deepcopy(sa)
            next_ap = _ap(next_sa)
            for repo_str, have_sha in have_shas.items():
                _record_brought_back(next_ap, repo_str, have_sha)
            next_ap["allow_rebase_update"] = True
            guidance = _resolve_branch_exists_prompt(
                str(row.get("branch") or ""), have_shas, resolve_item.get("answer_text"),
            )
            if use_resume:
                full_prompt = _resume_text(next_ap, guidance)
                resume_reason = "resolve_branch_exists"
            else:
                full_prompt = _resume_text(next_ap, RESUME_PREAMBLE, orig_task, guidance)
                resume_reason = "restart"
            prompt_path = _prompt_file(sr, f"{row['run_id']}-resolve-{resolve_item['id']}", full_prompt)
            next_ap["resume"] = {
                "prompt_file": prompt_path,
                "reason": resume_reason,
                **({"auto_continue": True} if not use_resume else {}),
            }
            for k in ("hold_messages", "processed", "auto_continue_stopped",
                      "auto_continue_blocked_reason", "auto_continue_not_resumable",
                      "denials_gate_raised"):
                next_ap.pop(k, None)
            if store.transition(
                row["run_id"], ["manual"], "queued",
                error_code=None, error_detail=None, wait_reason=None, resume_after=None,
                start_args=next_sa, exclude_custody=excluded_custody,
            ):
                wake.drop(sr, f"resolve-branch-{row['run_id']}")
                _log(sr, "resolve_branch_exists_queued", run_id=row["run_id"], repos=list(have_shas))
                out["answered"].append({"run_id": row["run_id"], "items": [resolve_item["id"]], "action": RESOLVE_AND_MERGE})
                hitl.mark_consumed(sr, resolve_item["id"])
            else:
                for cpath in fetched_clones:
                    _git(cpath, "update-ref", "-d", EXISTING_BRANCH_REF)
            continue
        item = _take_answer(sr, row)
        if item is None:
            continue
        code = _head_code(row)
        if code:
            again = items.h6(row, code)
            if again.get("channel") != "ops_recovery":
                ap["items"], ap["outcome"] = [*ap["items"], again["id"]], again["outcome"]
            ap["hold_messages"] = True
            store.set_fields(row["run_id"], start_args=sa, error_code=code, error_detail=code)
            out["manual"].append({"run_id": row["run_id"], "code": code})
        else:
            ap.pop("hold_messages", None)  # the owner asked for another go, like `run retry`
            store.set_fields(row["run_id"], start_args=sa)
            out["answered"].append({"run_id": row["run_id"], "items": [item["id"]]})
        hitl.mark_consumed(sr, item["id"])
    return True


def _environment_items(sr: Path, items: _Items, sched_cfg: dict | None, now: dt.datetime, out: dict) -> None:
    """One owner item per scope and cause of `env_health`, never one per run. A `config` record (a host's own
    status command says waiting cannot fix it) raises it at once; a `transient` one only once it has lasted
    `preflight.owner_after_min`. The open item is the only state: its origin names scope and cause, so a tick
    that died after opening it adopts it, and an item whose record is gone, changed cause or whose pool is no
    longer configured is closed. An item the owner closed is not opened again for the same failure."""
    conf = env_health.settings(sched_cfg)
    # Preflight off, or its setting unknown (no scheduling config): leftover pool records open nothing.
    limit = conf["owner_after_min"] if conf["enabled"] and sched_cfg is not None else None
    after = conf["owner_after_min"]
    pools = (sched_cfg or {}).get("pools")
    records = {f"{scope}|{rec['cause']}": (scope, rec) for scope, rec in env_health.entries(sr).items()
               if (limit is not None or not scope.startswith("pool:")) and not (scope.startswith("pool:") and isinstance(pools, dict) and scope[5:] not in pools)}
    every = [i for i in hitl.list_items(sr, status=None) if i.get("gate") == "H6"
             and (i.get("origin") or {}).get("record_kind") == "environment"]
    for item in every:
        ref = item["origin"].get("ref") or ""
        if sched_cfg is None and ref.startswith("pool:"):
            continue  # the pools are unknown (admission closed): close none
        if item["status"] == "open" and ref not in records:
            try:
                hitl.close_item(sr, item["id"], reason="environment_ok", by="autopilot")
            except hitl.HitlError:  # answered or closed in this very moment
                pass
    try:
        all_env_ops = [
            r for r in hitl.list_ops_recovery(sr, status=None)
            if r.get("source") == "autopilot:env_health"
        ]
    except Exception:  # noqa: BLE001
        all_env_ops = []
    open_env_ops = [r for r in all_env_ops if r.get("status") == "open"]
    expected_dkeys = {hitl.sanitize_dedupe_key(f"env_health:{r}", 300) for r in records}
    for ops_rec in open_env_ops:
        dkey = str(ops_rec.get("dedupe_key") or "")
        if sched_cfg is None and dkey.startswith("env_health:pool:"):
            continue
        if dkey.startswith("env_health:") and dkey not in expected_dkeys:
            try:
                hitl.resolve_ops_recovery(sr, ops_rec["id"], reason="environment_ok", by="autopilot", now=now)
            except Exception:  # noqa: BLE001
                pass
    for ref, (scope, rec) in records.items():
        if rec["kind"] != "config" and env_health.lasted_min(rec) < after:
            continue
        if any(i["origin"].get("ref") == ref and (i["status"] == "open" or (i.get("created_at") or "") >= rec["since"])
               for i in every):
            continue
        sanitized_dkey = hitl.sanitize_dedupe_key(f"env_health:{ref}", 300)
        if any(
            r.get("dedupe_key") == sanitized_dkey
            and (r.get("status") == "open" or (r.get("created_at") or "") >= rec["since"])
            for r in all_env_ops
        ):
            continue
        what, _, name = scope.partition(":")
        label = f"Repository {Path(name).name}" if what == "fetch" else f"Pool {name}"
        if rec["kind"] == "config":
            items.request_hard_gate(
                work_item_id=f"env:{ref}",
                gate="H6",
                hitl_type="permission_admin",
                title=f"{label} cannot be used ({rec['cause']})",
                body=(f"{label} has not been usable since {rec['since']} ({rec['cause']}; seen {rec['failures']} time(s), "
                      f"source: {rec['source']}). Its host's own status check says a person must act, for example sign in again. "
                      "This item closes by itself once the pool works again."),
                payload={
                    "kind": "h6_run_question",
                    "subtype": "environment",
                    "target_label": label,
                    "scope": scope,
                    "cause": str(rec["cause"]),
                    "since": str(rec["since"]),
                    "failure_count": int(rec["failures"] or 0),
                    "source": str(rec["source"]),
                    "choice_effects": {
                        "keep waiting": {"label": "知道了，先留着", "effect": "关闭提醒，环境恢复后会自动重试。", "reversible": True, "next": "环境恢复后自动关闭/继续"},
                    },
                },
                choices=["keep waiting"],
                recommended="keep waiting",
                urgency="normal",
                origin={"kind": "record", "record_kind": "environment", "ref": ref},
                error_code=str(rec.get("cause") or "env_config_error"),
            )
            continue
        hitl.record_ops_recovery(
            items.sr,
            code="env_unhealthy",
            title=f"{label} cannot be used ({rec['cause']})",
            detail=(f"{label} has not been usable since {rec['since']} ({rec['cause']}; seen {rec['failures']} time(s), "
                    f"source: {rec['source']})."),
            source="autopilot:env_health",
            action="retry",
            dedupe_key=f"env_health:{ref}",
            now=items.now,
        )


def _branch_head_sha(repo: str | Path | None, branch: str | None) -> str | None:
    """Return the commit SHA of `refs/heads/<branch>` in `repo`, or None."""
    if not (repo and branch):
        return None
    repo_path = Path(repo)
    if not repo_path.is_dir():
        return None
    proc = _git(repo_path, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}", timeout=15)
    if proc is not None and proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


def _is_branch_merged_into_base(
    repo: str | Path | None,
    branch: str | None,
    base: str | None = None,
    *,
    base_branch: str | None = None,
) -> bool:
    """Return True when `refs/heads/<branch>` has landed in its target base ref.

    Reuses `ready_reconcile.target_refs_for_repo` and `ready_reconcile.check_merged` so ancestor,
    cherry-pick (`patch_equivalent`), and bundled/squashed (`content_equivalent`) merges into
    feature/integration or default base branches are detected fail-closed.
    """
    if not (repo and branch):
        return False
    repo_path = Path(repo)
    if not repo_path.is_dir():
        return False
    bproc = _git(repo_path, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}", timeout=15)
    if bproc is None or bproc.returncode != 0 or not bproc.stdout.strip():
        return False
    branch_sha = bproc.stdout.strip()
    target_refs = ready_reconcile.target_refs_for_repo(repo_path, base=base, base_branch=base_branch)
    if not target_refs:
        return False
    is_merged, _reason, _into = ready_reconcile.check_merged(repo_path, branch_sha, target_refs)
    return is_merged


def _h4_target_entries(
    row: dict | None,
    ap: dict | None,
    *,
    changed: list[dict] | None = None,
    repo: str | Path | None = None,
    branch: str | None = None,
    base: str | None = None,
    base_branch: str | None = None,
    resolve_repo: Callable[[str], Path | None] | None = None,
) -> list[dict]:
    """Return all repo target dicts (`repo`, `branch`, `base`, `base_branch`, `name`) for an H4 item."""
    ap = ap or {}
    row_branch = branch or (row or {}).get("branch") or ap.get("branch")
    if changed:
        out: list[dict] = []
        for entry in changed:
            if not isinstance(entry, dict) or not entry.get("repo"):
                continue
            out.append({
                "name": entry.get("name"),
                "repo": str(entry["repo"]),
                "branch": entry.get("branch") or row_branch,
                "base": entry.get("base") or ap.get("base"),
                "base_branch": entry.get("base_branch") or ap.get("base_branch"),
            })
        if out:
            return out
    saved = ap.get("brought_back_entries")
    if isinstance(saved, list) and saved:
        out = [
            {
                "name": e.get("name"),
                "repo": str(e["repo"]),
                "branch": e.get("branch") or row_branch,
                "base": e.get("base") or ap.get("base"),
                "base_branch": e.get("base_branch") or ap.get("base_branch"),
            }
            for e in saved
            if isinstance(e, dict) and e.get("repo")
        ]
        if out:
            return out
    ap_repos = ap.get("repos")
    if isinstance(ap_repos, list) and ap_repos:
        all_entries: list[dict] = []
        present_entries: list[dict] = []
        for e in ap_repos:
            if not isinstance(e, dict) or not e.get("repo"):
                continue
            item = {
                "name": e.get("name"),
                "repo": str(e["repo"]),
                "branch": e.get("branch") or row_branch,
                "base": e.get("base") or ap.get("base"),
                "base_branch": e.get("base_branch") or ap.get("base_branch"),
            }
            all_entries.append(item)
            if _branch_head_sha(item["repo"], item["branch"]) is not None:
                present_entries.append(item)
        if present_entries:
            return present_entries
        if all_entries:
            return all_entries
    single_repo = repo or ap.get("repo")
    if single_repo:
        return [{
            "name": (ap.get("item") or {}).get("repos", [None])[0]
            if isinstance((ap.get("item") or {}).get("repos"), list) and len((ap.get("item") or {}).get("repos") or []) == 1
            else None,
            "repo": str(single_repo),
            "branch": row_branch,
            "base": base or ap.get("base"),
            "base_branch": base_branch or ap.get("base_branch"),
        }]
    if resolve_repo is not None:
        repos_list = (ap.get("item") or {}).get("repos") or []
        resolved_entries: list[dict] = []
        present_resolved: list[dict] = []
        for rname in repos_list:
            resolved = resolve_repo(rname)
            if resolved is None:
                continue
            item = {
                "name": rname,
                "repo": str(resolved),
                "branch": row_branch,
                "base": base or ap.get("base"),
                "base_branch": base_branch or ap.get("base_branch"),
            }
            resolved_entries.append(item)
            if _branch_head_sha(item["repo"], item["branch"]) is not None:
                present_resolved.append(item)
        if present_resolved:
            return present_resolved
        if resolved_entries:
            return resolved_entries
    return []


def _all_branches_merged_into_base(targets: list[dict]) -> bool:
    """Return True only when every target repo branch exists and is merged into its own target base."""
    if not targets:
        return False
    return all(
        _is_branch_merged_into_base(
            t.get("repo"),
            t.get("branch"),
            t.get("base"),
            base_branch=t.get("base_branch"),
        )
        for t in targets
    )


def _branch_heads_binding(targets: list[dict]) -> str | None:
    """Deterministic branch-head binding across one or more changed repos.

    Delegates to `ready_reconcile.branch_head_binding` so H4 creation and reconciliation share
    one exact digest format.
    """
    return ready_reconcile.branch_head_binding(targets, resolve_paths=False)


def _brought_back_changed_entries(row: dict, ap: dict) -> list[dict]:
    """Resolve brought-back local branches directly in target repo(s) when the run's clone was cleaned."""
    saved = ap.get("brought_back_entries")
    if isinstance(saved, list) and saved:
        out: list[dict] = []
        for e in saved:
            if not isinstance(e, dict):
                continue
            r, br = e.get("repo"), e.get("branch") or row.get("branch")
            if r and br and _branch_head_sha(r, br) is not None:
                out.append({**e, "repo": str(r), "branch": br})
        return out
    entries = _repo_entries(row, ap)
    out = []
    for e in entries:
        r, br, base = e.get("repo"), e.get("branch") or row.get("branch"), e.get("base")
        if not (r and br) or _branch_head_sha(r, br) is None:
            continue
        if base:
            ahead = _git(r, "rev-list", "--count", f"{base}..refs/heads/{br}", timeout=15)
            if ahead is not None and ahead.returncode == 0:
                try:
                    if int(ahead.stdout.strip() or 0) < 1:
                        continue
                except ValueError:
                    pass
        out.append({
            "name": e.get("name"),
            "repo": str(r),
            "branch": br,
            "base": base,
            "base_branch": e.get("base_branch") or ap.get("base_branch"),
        })
    return out


def _resolve_ops_recovery_for_run(
    sr: Path,
    *,
    run_id: str | None = None,
    work_item_id: str | None = None,
    source: str | None = None,
    reason: str = "run_succeeded",
    now: dt.datetime | None = None,
) -> list[str]:
    """Automatically resolve open `ops_recovery` items tied to a succeeded/completed run or work item."""
    if not (run_id or work_item_id):
        return []
    sanitized_run = hitl.sanitize_binding_value(str(run_id), 200) if run_id else None
    redacted_run = hitl.redact(str(run_id), 200) if run_id else None
    sanitized_wi = hitl.sanitize_binding_value(str(work_item_id), 200) if work_item_id else None
    redacted_wi = hitl.redact(str(work_item_id), 200) if work_item_id else None
    run_candidates = {v for v in (run_id, sanitized_run, redacted_run) if v and v != "<id>"}
    wi_candidates = {v for v in (work_item_id, sanitized_wi, redacted_wi) if v and v != "<id>"}
    resolved_ids: list[str] = []
    try:
        open_ops = hitl.list_ops_recovery(sr, status="open")
    except Exception:  # noqa: BLE001
        return []
    for rec in open_ops:
        if source and rec.get("source") != source:
            continue
        binding = rec.get("binding") or {}
        b_run = binding.get("run_id")
        b_wi = binding.get("work_item_id")
        matched = bool(
            (b_run and b_run in run_candidates)
            or (b_wi and b_wi in wi_candidates)
        )
        if not matched:
            continue
        try:
            res = hitl.resolve_ops_recovery(sr, rec["id"], reason=reason, by="autopilot", now=now)
            if res is not None:
                resolved_ids.append(rec["id"])
        except Exception:  # noqa: BLE001
            continue
    return resolved_ids


def _open_h6_safe(
    sr: Path,
    store: RunStore,
    items: _Items,
    row: dict,
    sa: dict,
    ap: dict,
    code: str,
    now: dt.datetime | None = None,
    *,
    persist: bool = False,
) -> dict | None:
    """Open an H6 item, routing `admission_denied` to `ops_recovery` so one row never wedges `_finished`/`_escalate`."""
    excluded_custody = ("abandoned", "releasing", "released", "stopped")
    cur_row = store.get_run(row["run_id"])
    if cur_row is not None and _ap(_sa(cur_row)).get("custody") in excluded_custody:
        return None
    try:
        return items.h6(row, code)
    except hitl.HitlError as exc:
        if exc.code != "admission_denied":
            raise
        reason = f"admission_denied:{code}"
        _record_pre_hitl_guard_block(
            sr, gate="H6", row=row, code=code, reason=reason, now=now,
        )
        if persist:
            next_sa = copy.deepcopy(sa)
            next_ap = _ap(next_sa)
            next_ap["hitl_suppressed"] = reason
            if store.set_fields_if_custody_not(
                row["run_id"], row["status"], excluded_custody, start_args=next_sa,
            ):
                sa.clear()
                sa.update(next_sa)
                ap.clear()
                ap.update(next_ap)
                sa["autopilot"] = ap
        else:
            ap["hitl_suppressed"] = reason
        return None


def _apply_h6_guard_suppression(
    sr: Path,
    store: RunStore,
    row: dict,
    sa: dict,
    ap: dict,
    code: str,
    block_reason: str,
    out: dict,
    now: dt.datetime | None = None,
    *,
    persist: bool = True,
) -> str:
    """Record a Pre-HITL Guard H6 suppression and prevent `_sweep_unhandled_failures` from diagnosing it.

    Returns the run's final status (`'done'` if an empty worktree was cleaned, else `'manual'`)."""
    _record_pre_hitl_guard_block(
        sr, gate="H6", row=row, code=code, reason=block_reason, now=now,
    )
    excluded_custody = ("abandoned", "releasing", "released", "stopped")
    next_sa = copy.deepcopy(sa)
    next_ap = _ap(next_sa)
    next_ap["hitl_suppressed"] = block_reason
    transition_failed = False
    if (block_reason == "empty_worktree"
            and _effective_liveness(row) == "exited"
            and next_ap.get("custody") not in excluded_custody):
        wt = row.get("worktree")
        clean_sa = copy.deepcopy(next_sa)
        clean_ap = _ap(clean_sa)
        clean_ap["cleaned"] = True
        clean_ap["processed"] = "done"
        if store.transition(
            row["run_id"], ["manual"], "done", error_code=code,
            error_detail=f"empty_worktree_cleaned:{code}", start_args=clean_sa,
            exclude_custody=excluded_custody,
        ):
            sa.clear()
            sa.update(clean_sa)
            ap.clear()
            ap.update(clean_ap)
            sa["autopilot"] = ap
            if _inside(sr, wt):
                shutil.rmtree(wt, ignore_errors=True)
            out.setdefault("cleaned", []).append(row["run_id"])
            return "done"
        transition_failed = True
    if persist:
        if store.set_fields_if_custody_not(
            row["run_id"], row["status"], excluded_custody, start_args=next_sa,
        ):
            sa.clear()
            sa.update(next_sa)
            ap.clear()
            ap.update(next_ap)
            sa["autopilot"] = ap
    elif not transition_failed:
        sa.clear()
        sa.update(next_sa)
        ap.clear()
        ap.update(next_ap)
        sa["autopilot"] = ap
    return "manual"


def _is_progressed_run(r: dict) -> bool:
    """True when `r` represents a real implementation run showing forward progress (not prep/diagnose/repro/failed)."""
    st = r.get("status")
    if st not in ("running", "ready", "done"):
        return False
    r_ap = _ap(_sa(r))
    if r_ap.get("prep") or r_ap.get("diagnose") or r_ap.get("repro"):
        return False
    if st == "done":
        err = str(r.get("error_code") or "")
        detail = str(r.get("error_detail") or "")
        if detail.startswith("empty_worktree_cleaned"):
            return False
        if err and err != "nothing_to_do":
            return False
    return True


def _parse_iso_utc(ts: Any) -> dt.datetime | None:
    """Parse a timezone-aware ISO-8601 timestamp into UTC; return None if naive or invalid."""
    if not isinstance(ts, str):
        return None
    text = ts.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(dt.timezone.utc)


def _is_progressed_sibling(
    r: dict,
    *,
    src_run_id: str | None,
    src_created: str,
    src_status: str | None = None,
) -> bool:
    """True when sibling run `r` shows verified forward progress at or after `src_created`."""
    if r["run_id"] == src_run_id or not _is_progressed_run(r):
        return False
    r_dt = _parse_iso_utc(r.get("created_at"))
    src_dt = _parse_iso_utc(src_created)
    if r_dt is None or src_dt is None:
        return False
    if r_dt < src_dt:
        return False
    if r.get("status") == "ready":
        # Concurrent sibling `ready` runs (especially unprocessed ones not yet verified
        # by `_finished`) must not suppress or close each other's HITL cards.
        if src_status == "ready":
            return False
        r_ap = _ap(_sa(r))
        if not r_ap.get("processed") and not r_ap.get("applied") and not r_ap.get("accepted"):
            return False
        if r_dt == src_dt and not r_ap.get("applied") and not r_ap.get("accepted"):
            return False
    return True


def _is_protected_h4(item: dict) -> bool:
    """True for hard-gate or post-merge H4 items that must never be auto-closed."""
    if item.get("hard_gate"):
        return True
    origin = item.get("origin") or {}
    if origin.get("post_merge_sha"):
        return True
    return "It was merged to main as " in str(item.get("body") or "")


def _h4_failure_code(item: dict) -> str | None:
    """Read structured H4 failure code from `origin`, falling back to legacy body prose."""
    origin = item.get("origin") or {}
    code = origin.get("failure_code") or origin.get("code")
    if isinstance(code, str) and code.strip():
        return code.strip()
    m = _H4_BODY_CODE_RE.search(str(item.get("body") or ""))
    return m.group(1) if m else None


def _record_pre_hitl_guard_block(
    sr: Path,
    *,
    gate: str,
    row: dict | None,
    code: str | None,
    reason: str,
    work_item_id: str | None = None,
    now: dt.datetime | None = None,
) -> None:
    """Log a Pre-HITL Guard block and record it in the isolated ops_recovery channel."""
    rid = (row or {}).get("run_id")
    wi = work_item_id or (row or {}).get("work_item_ref")
    try:
        hitl.record_ops_recovery(
            sr,
            code=str(code or reason),
            title=f"Pre-HITL guard blocked {gate} ({reason}) for {wi or rid or 'item'}",
            detail=reason,
            source="pre_hitl_guard",
            action="suppressed",
            work_item_id=wi,
            run_id=rid,
            now=now,
        )
    except Exception:  # noqa: BLE001 - best-effort ops channel never blocks tick
        pass
    _log(sr, "pre_hitl_guard_blocked", gate=gate, run_id=rid, work_item=wi, code=code, reason=reason)


def pre_hitl_guard(
    sr: Path,
    store: RunStore | None = None,
    *,
    row: dict | None = None,
    work_item_id: str | None = None,
    created_at: str | None = None,
    repo: str | Path | None = None,
    branch: str | None = None,
    base: str | None = None,
    base_branch: str | None = None,
    repos: list[dict] | None = None,
    code: str | None = None,
    outcome: dict | None = None,
    hard_gate: bool = False,
    ignore_hold_messages: bool = False,
) -> tuple[bool, str | None]:
    """D-9b711ba7 Layer 3 Pre-HITL Guard: verify before opening a human HITL card.

    Returns `(allow, block_reason)`. Hard gates always pass through.
    Blocks: already merged branches, progressed/closed work items, and empty worktrees
    with no questions (recoverable H4 error codes are handled beforehand by
    `_auto_accept_recovery` / `_maybe_auto_continue` and `hitl.open_item`'s allowlist)."""
    if hard_gate:
        return True, None
    wi = work_item_id or (row or {}).get("work_item_ref")
    src_run_id = (row or {}).get("run_id")
    if repos:
        if _all_branches_merged_into_base(repos):
            return False, "already_merged"
    elif repo and branch and _is_branch_merged_into_base(repo, branch, base, base_branch=base_branch):
        return False, "already_merged"
    src_created = str((row or {}).get("created_at") or created_at or "")
    if store is not None and wi and src_created:
        src_status = (row or {}).get("status")
        for st in ("running", "ready", "done"):
            for r in _rows(store, st):
                if r.get("work_item_ref") != wi:
                    continue
                if _is_progressed_sibling(
                    r, src_run_id=src_run_id, src_created=src_created, src_status=src_status,
                ):
                    return False, "work_item_progressed"
    has_needs = bool(isinstance(outcome, dict) and (outcome.get("needs") or outcome.get("outcome") in run_outcome.ASKING))
    if row is not None and row.get("status") == "manual" and not has_needs and code in ("timeout", "runner"):
        row_ap = _ap(_sa(row))
        excluded = (
            row.get("kind") == "scheduled"
            or _is_plain_workspace(row, row_ap)
            or bool(row_ap.get("repro") or row_ap.get("prep") or row_ap.get("diagnose"))
            or row_ap.get("custody") in ("abandoned", "releasing", "released", "stopped")
        )
        has_hold = bool(row_ap.get("hold_messages")) and not ignore_hold_messages
        if not excluded and not has_hold and not _has_undelivered_answer(sr, row, outcome) and not _queued_messages(sr, row["run_id"]):
            wt = row.get("worktree")
            wt_missing = not wt or not Path(wt).exists()
            report = None if wt_missing else _work_report(row, row_ap)
            if _is_truly_empty_worktree(row, row_ap, report, wt_missing=wt_missing):
                return False, "empty_worktree"
    return True, None


_H4_BODY_CODE_RE = re.compile(
    r"(?:It was not applied automatically|loome did not accept it|Pre-review did not pass):\s*([a-z0-9_]+)"
)


def _close_obsolete(sr: Path, store: RunStore, out: dict,
                    resolve_repo: Callable[[str], Path | None] | None = None,
                    just_opened: set[str] | None = None) -> None:
    """Close open HITL items that no longer require human action and requeue recoverable H4 runs.

    Handles:
    - Obsolete/duplicate H6 items for runs that left `manual` or were superseded.
    - Empty H6 `timeout`/`runner` cards (0 commits, 0 files, no questions): auto-clean folder and close.
    - Duplicate open H4 items for the same work item (keep only the newest; preserve hard gates).
    - Already-merged open H4 items whose branch is already in its target base branch.
    - Recoverable open H4 items (`review_malformed`, `review_empty`, `review_quota`, `review_unavailable`,
      `review_timeout`, `review_failed`, `fetch_failed`, `main_moved`, `check_failed`,
      `review_must_fix`): close bogus H4 and re-enter auto-recovery when resumable.
    - Stale `failure_triage` escalations (`not_reproduced`, already `resolved`, or work item progressed;
      preserve hard gates).
    """
    asked = _h6_items(sr)
    by_run: dict[str, list[dict]] = {}
    for i in asked.values():
        by_run.setdefault((i.get("origin") or {}).get("run_id"), []).append(i)
    for item in asked.values():
        origin = item.get("origin") or {}
        if origin.get("purpose") == "failure_escalation":
            continue
        if item.get("status") != "open" or origin.get("purpose") != NOTICE or not origin.get("run_id"):
            continue
        row = store.get_run(origin["run_id"])
        if row is None:
            continue
        reason: str | None = None
        if row["status"] != "manual":
            reason = f"run_{row['status']}" if row["status"] in ("ready", "done", "failed") else "run_resumed"
        else:
            sa = _sa(row)
            ap = _ap(sa)
            known = {i: n for n, i in enumerate(ap.get("items") or [])}
            newest = max(by_run[row["run_id"]], key=lambda i: (i.get("created_at") or "", known.get(i["id"], -1)))
            if item["id"] != newest["id"]:
                reason = "superseded"
            else:
                if item["id"] not in known:
                    ap["items"] = [*known, item["id"]]
                    store.set_fields(row["run_id"], start_args=sa)
                # Empty timeout/runner card with no questions: auto-clean and close.
                err_code = row.get("error_code") or ""
                if (err_code in ("timeout", "runner")
                        and not item.get("hard_gate")
                        and not item.get("questions")
                        and item.get("admission_class") != "human_reply"
                        and _effective_liveness(row) == "exited"
                        and not ap.get("hold_messages")
                        and not _has_undelivered_answer(sr, row)
                        and not _queued_messages(sr, row["run_id"])
                        and not ap.get("repro") and not ap.get("prep") and not ap.get("diagnose")
                        and row.get("kind") != "scheduled"
                        and not _is_plain_workspace(row, ap)):
                    has_asking_outcome = any(
                        isinstance(oc, dict) and (oc.get("outcome") in run_outcome.ASKING or bool(oc.get("needs")))
                        for oc in (item.get("outcome"), ap.get("outcome"))
                    )
                    if not has_asking_outcome:
                        disk_oc = _outcome(sr, row)
                        has_asking_outcome = isinstance(disk_oc, dict) and (
                            disk_oc.get("outcome") in run_outcome.ASKING or bool(disk_oc.get("needs"))
                        )
                    if not has_asking_outcome:
                        wt = row.get("worktree")
                        wt_missing = not wt or not Path(wt).exists()
                        report = None if wt_missing else _work_report(row, ap)
                        if _is_truly_empty_worktree(row, ap, report, wt_missing=wt_missing):
                            ap["cleaned"] = True
                            ap["processed"] = "done"
                            if store.transition(
                                row["run_id"], ["manual"], "done", error_code=err_code,
                                error_detail=f"empty_worktree_cleaned:{err_code}", start_args=sa,
                                exclude_custody=("abandoned", "releasing", "released", "stopped"),
                            ):
                                if not wt_missing and _inside(sr, wt):
                                    shutil.rmtree(wt, ignore_errors=True)
                                out["cleaned"].append(row["run_id"])
                                reason = "empty_worktree_cleaned"
        if reason is None:
            continue
        try:
            hitl.close_item(sr, item["id"], reason=reason, by="autopilot")
        except hitl.HitlError:  # answered in this very moment: the answer wins
            continue
        out["closed_questions"].append({"id": item["id"], "run_id": row["run_id"], "reason": reason})

    # Reconcile open H4 items and stale failure_triage escalations.
    opened_this_tick = set(just_opened or ())
    all_open = hitl.list_items(sr, status="open", include_notices=False)
    h4_by_wi: dict[str, list[tuple[int, dict, dict | None]]] = {}
    all_runs_by_wi: dict[str, list[dict]] = {}
    for st in ("queued", "running", "ready", "manual", "waiting", "interrupted", "done"):
        for r in _rows(store, st):
            wi = r.get("work_item_ref")
            if wi:
                all_runs_by_wi.setdefault(wi, []).append(r)

    for idx, item in enumerate(all_open):
        origin = item.get("origin") or {}
        gate = item.get("gate")
        # Migrate legacy non-hard-gate failure cards from items.jsonl into ops_recovery.jsonl.
        oc = item.get("outcome")
        has_asking_outcome = isinstance(oc, dict) and (
            bool(oc.get("needs")) or oc.get("outcome") in run_outcome.ASKING
        )
        if (
            item["id"] not in opened_this_tick
            and not item.get("hard_gate")
            and not item.get("questions")
            and not has_asking_outcome
            and item.get("admission_class") != "human_reply"
        ):
            legacy_code = (
                str(origin.get("failure_code") or "").strip()
                or str((item.get("apply_status") or {}).get("code") or "").strip()
            )
            if not legacy_code and (item.get("review") or {}).get("status") == "ops_error":
                legacy_code = str((item.get("review") or {}).get("code") or "ops_error").strip()
            is_legacy_prep_card = (
                origin.get("purpose") == NOTICE
                and item.get("choices") == ["keep waiting"]
                and "cannot be prepared" in str(item.get("title") or "")
            )
            if is_legacy_prep_card and not legacy_code:
                legacy_code = "prepare_failed"
            h6_row = store.get_run(origin["run_id"]) if (gate == "H6" and origin.get("run_id")) else None
            if not legacy_code and h6_row is not None:
                rc = str(h6_row.get("error_code") or "").strip()
                if rc in structured_hitl.OPS_ERROR_CODES:
                    legacy_code = rc
            skip_h6_answer = RESOLVE_AND_MERGE in (item.get("choices") or [])
            oc_candidates = [oc]
            if h6_row is not None:
                h6_ap = _ap(_sa(h6_row))
                oc_candidates.extend([h6_ap.get("outcome"), _outcome(sr, h6_row)])
            has_row_asking = any(
                isinstance(oc_x, dict)
                and (
                    oc_x.get("outcome") in run_outcome.ASKING
                    or bool(oc_x.get("needs"))
                    or (gate == "H6" and bool(str(oc_x.get("message") or "").strip()))
                )
                for oc_x in oc_candidates
            )
            if has_row_asking or (
                h6_row is not None
                and (_has_undelivered_answer(sr, h6_row) or _queued_messages(sr, h6_row["run_id"]))
            ):
                skip_h6_answer = True
            is_legacy_ft = origin.get("record_kind") == "failure_triage"
            ft_rec_mig = None
            if is_legacy_ft and origin.get("ref"):
                ft_rec_mig = failure_triage.load_failure(sr, origin["ref"], fail_open=True)
                if not legacy_code:
                    legacy_code = str((ft_rec_mig or {}).get("error_code") or (ft_rec_mig or {}).get("code") or "failure_triage").strip()
            h4_eligible = False
            h4_stale_reconcilable = False
            if gate == "H4" and origin.get("run_id"):
                h4_row_mig = store.get_run(origin["run_id"])
                if h4_row_mig is not None and h4_row_mig.get("status") in ("ready", "done"):
                    h4_ap_mig = _ap(_sa(h4_row_mig))
                    h4_aa_mig = h4_ap_mig.get("auto_accept") or {}
                    h4_rec_code = _h4_failure_code(item)
                    if not (
                        h4_ap_mig.get("h4_recovery_requeued")
                        or h4_ap_mig.get("auto_continue_stopped")
                        or h4_ap_mig.get("auto_continue_not_resumable")
                        or h4_aa_mig.get("escalated_reason")
                    ):
                        h4_eligible = True
                    elif (
                        h4_rec_code in _RECONCILABLE_STALE_CODES
                        and _is_stale_escalated_reason(
                            h4_aa_mig.get("escalated_reason"),
                            h4_rec_code,
                            escalated_generation=h4_aa_mig.get("escalated_generation"),
                        )
                        and not (h4_ap_mig.get("reconciler_attempts") or {}).get(h4_rec_code)
                    ):
                        if h4_rec_code == "main_not_synced":
                            if not (h4_ap_mig.get("reconciler_attempts") or {}).get("main_not_synced_failed"):
                                h4_targets_mig = _h4_target_entries(h4_row_mig, h4_ap_mig, resolve_repo=resolve_repo)
                                h4_stale_reconcilable = bool(h4_targets_mig) and all(
                                    (r_o := _git(t["repo"], "remote", "get-url", "origin")) is not None and r_o.returncode == 0
                                    for t in h4_targets_mig
                                    if t.get("repo")
                                )
                        else:
                            h4_stale_reconcilable = True
            skip_h4_requeue = bool(
                gate == "H4"
                and (
                    h4_stale_reconcilable
                    or (
                        h4_eligible
                        and (legacy_code in _H4_RECOVERABLE_CODES or _h4_failure_code(item) in _H4_RECOVERABLE_CODES)
                    )
                )
            )
            ft_meta = (ft_rec_mig or {}).get("meta") or {}
            is_hard_legacy = bool(
                legacy_code in failure_triage.HARD_GATE_ERROR_CODES
                or origin.get("post_merge_sha")
                or ft_meta.get("post_merge_sha")
                or ft_meta.get("applied_sha")
                or (ft_rec_mig or {}).get("source") == "tick_error"
                or _is_protected_h4(item)
            )
            if (
                legacy_code
                and not is_hard_legacy
                and not skip_h6_answer
                and not skip_h4_requeue
                and (is_legacy_prep_card or legacy_code in structured_hitl.OPS_ERROR_CODES)
            ):
                pf_data = _load_failures(sr) if is_legacy_prep_card else {}
                pf_wi_ref = next(
                    (
                        k for k, pf_rec in pf_data.items()
                        if isinstance(pf_rec, dict) and pf_rec.get("hitl") == item["id"]
                    ),
                    None,
                )
                wi_ref = (
                    (item.get("binding") or {}).get("work_item_id")
                    or origin.get("work_item")
                    or (ft_rec_mig or {}).get("work_item")
                    or (store.get_run(origin.get("run_id") or "") or {}).get("work_item_ref")
                    or pf_wi_ref
                )
                mig_source = (
                    f"failure_triage:{(ft_rec_mig or {}).get('source') or 'unknown'}"
                    if is_legacy_ft
                    else ("autopilot:prepare_failed" if is_legacy_prep_card else "autopilot:legacy_migration")
                )
                try:
                    ops_mig = hitl.record_ops_recovery(
                        sr,
                        code=legacy_code,
                        title=str(item.get("title") or f"Migrated {item['id']}"),
                        detail=str(item.get("body") or ""),
                        source=mig_source,
                        action="triage",
                        work_item_id=wi_ref,
                        run_id=origin.get("run_id"),
                        dedupe_key=f"legacy:{item['id']}",
                    )
                    if is_legacy_prep_card:
                        pf_changed = False
                        for pf_rec in pf_data.values():
                            if isinstance(pf_rec, dict) and pf_rec.get("hitl") == item["id"]:
                                pf_rec.pop("hitl", None)
                                pf_rec["ops_recovery"] = ops_mig["id"]
                                pf_changed = True
                        if pf_changed:
                            _save_failures(sr, pf_data)
                    hitl.close_item(sr, item["id"], reason="migrated_ops_recovery", by="autopilot")
                    if is_legacy_ft and ft_rec_mig is not None and ft_rec_mig.get("state") != "resolved":
                        try:
                            failure_triage.update_failure(
                                sr, origin["ref"], state="resolved",
                                append_trace=[f"migrated_ops_recovery: {item['id']}"],
                            )
                        except Exception:  # noqa: BLE001
                            pass
                    out["closed_questions"].append({
                        "id": item["id"],
                        "run_id": origin.get("run_id"),
                        "reason": "migrated_ops_recovery",
                    })
                    continue
                except hitl.HitlError:
                    pass
        if gate == "H4" and origin.get("run_id"):
            row = store.get_run(origin["run_id"])
            wi = (row or {}).get("work_item_ref") or origin.get("run_id")
            h4_by_wi.setdefault(wi, []).append((idx, item, row))
        elif origin.get("record_kind") == "failure_triage":
            if item.get("hard_gate"):
                continue
            fkey = origin.get("ref")
            ft_rec = failure_triage.load_failure(sr, fkey, fail_open=True) if fkey else None
            err_code = (ft_rec or {}).get("error_code") or ""
            if (err_code in failure_triage.HARD_GATE_ERROR_CODES
                    or ((ft_rec or {}).get("meta") or {}).get("post_merge_sha")):
                continue
            ft_diag = (ft_rec or {}).get("diagnosis")
            explicit_diag_hitl = bool(
                isinstance(ft_diag, dict)
                and ft_diag.get("action") == "hitl"
                and not ft_diag.get("rail_reason")
            )
            has_diag_human_question = bool(
                item.get("admission_class") == "human_reply"
                or item.get("questions")
                or explicit_diag_hitl
            )
            close_reason: str | None = None
            if (not has_diag_human_question
                    and ("(not_reproduced)" in str(item.get("title") or "") or err_code == "not_reproduced")):
                close_reason = "not_reproduced_suppressed"
            elif ft_rec is not None and ft_rec.get("state") == "resolved":
                close_reason = "resolved"
            elif not has_diag_human_question:
                wi = origin.get("work_item") or (ft_rec or {}).get("work_item")
                src_run_id = origin.get("run_id") or (ft_rec or {}).get("run_id")
                src_row = store.get_run(src_run_id) if src_run_id else None
                src_created = str((src_row or {}).get("created_at") or (item.get("created_at") or ""))
                src_status = (src_row or {}).get("status")
                if wi and src_created and any(
                    _is_progressed_sibling(
                        r, src_run_id=src_run_id, src_created=src_created, src_status=src_status,
                    )
                    for r in all_runs_by_wi.get(wi, ())
                ):
                    close_reason = "work_item_progressed"
            if close_reason:
                try:
                    hitl.close_item(sr, item["id"], reason=close_reason, by="autopilot")
                except hitl.HitlError:
                    continue
                if ft_rec is not None and ft_rec.get("state") != "resolved":
                    try:
                        failure_triage.update_failure(sr, fkey, state="resolved",
                                                      append_trace=[f"auto-closed {item['id']}: {close_reason}"])
                    except Exception:  # noqa: BLE001
                        pass
                out["closed_questions"].append({"id": item["id"], "run_id": origin.get("run_id"), "reason": close_reason})

    # Duplicate H4, already-merged H4, and recoverable H4 auto-reentry.
    for wi, pairs in h4_by_wi.items():
        pairs_sorted = sorted(
            pairs,
            key=lambda p: (p[1].get("created_at") or "", 1 if p[1]["id"] in opened_this_tick else 0, p[0]),
        )
        for _old_idx, old_item, old_row in pairs_sorted[:-1]:
            if _is_protected_h4(old_item) or old_item["id"] in opened_this_tick:
                continue
            try:
                hitl.close_item(sr, old_item["id"], reason="superseded", by="autopilot")
            except hitl.HitlError:
                continue
            out["closed_questions"].append({
                "id": old_item["id"],
                "run_id": (old_row or {}).get("run_id"),
                "reason": "superseded",
            })
        _idx, item, row = pairs_sorted[-1]
        if row is None or _is_protected_h4(item):
            continue
        sa = _sa(row)
        ap = _ap(sa)
        targets = _h4_target_entries(row, ap, resolve_repo=resolve_repo)
        if _all_branches_merged_into_base(targets):
            try:
                hitl.close_item(sr, item["id"], reason="already_merged", by="autopilot")
            except hitl.HitlError:
                continue
            _resolve_ops_recovery_for_run(
                sr, run_id=row["run_id"], work_item_id=row.get("work_item_ref"), reason="already_merged",
            )
            out["closed_questions"].append({"id": item["id"], "run_id": row["run_id"], "reason": "already_merged"})
            continue
        bound_head = (item.get("binding") or {}).get("branch_head")
        cur_head = _branch_heads_binding(targets) if bound_head else None
        if bound_head and cur_head and cur_head != bound_head:
            try:
                hitl.close_item(sr, item["id"], reason="superseded", by="autopilot")
            except hitl.HitlError:
                continue
            out["closed_questions"].append({"id": item["id"], "run_id": row["run_id"], "reason": "superseded"})
            continue
        if item["id"] in opened_this_tick or ap.get("h4_recovery_requeued"):
            continue  # never immediately requeue an H4 just opened in this tick or already requeued once
        esc_reason = (ap.get("auto_accept") or {}).get("escalated_reason")
        esc_broken_reason: str | None = None
        if esc_reason:
            env_health_map = _probe_targets_env_health(sr, targets)
            cur_gen = _delivery_generation(
                targets,
                h4_answer_id=_latest_h4_answer_id(sr, row.get("run_id")),
                env_health_map=env_health_map,
            )
            can_break, esc_broken_reason = _should_break_escalation_latch(
                ap, current_generation=cur_gen, env_health_map=env_health_map,
            )
            if not can_break:
                continue  # same generation or non-breakable escalation
        elif ap.get("auto_continue_stopped") or ap.get("auto_continue_not_resumable"):
            continue  # already exhausted automatic recovery budget or non-resumable
        if esc_broken_reason and row.get("status") in ("ready", "done"):
            if _effective_liveness(row) != "exited":
                continue
            if ap.get("custody") not in ("abandoned", "releasing", "released", "stopped") and targets:
                all_present = all(
                    _branch_head_sha(t.get("repo"), t.get("branch")) is not None
                    for t in targets
                )
                if all_present and esc_broken_reason == "env_recovered" and _h4_failure_code(item) == "main_not_synced":
                    sync_ok = True
                    for t in targets:
                        repo_p = t.get("repo")
                        if not repo_p:
                            continue
                        has_origin = _git(repo_p, "remote", "get-url", "origin")
                        if has_origin is not None and has_origin.returncode == 0:
                            if not _auto_heal_main_not_synced(repo_p, sr=sr).get("ok"):
                                sync_ok = False
                                break
                    if not sync_ok:
                        continue
                if all_present:
                    next_sa = copy.deepcopy(sa)
                    next_ap = _ap(next_sa)
                    _clear_escalation_latch(next_ap)
                    next_ap.pop("processed", None)
                    next_ap.pop("accepted", None)
                    next_ap.pop("pre_review", None)
                    next_ap.pop("review", None)
                    next_ap.pop("reviews", None)
                    next_ap.pop("safety_paths", None)
                    next_ap.pop("auto_accept", None)
                    excluded_custody = ("abandoned", "releasing", "released", "stopped")
                    if row["status"] != "ready":
                        updated = store.transition(
                            row["run_id"], [row["status"]], "ready",
                            error_code=None, error_detail=None, start_args=next_sa,
                            exclude_custody=excluded_custody,
                        )
                    else:
                        updated = store.set_fields_if_custody_not(
                            row["run_id"], "ready", excluded_custody, start_args=next_sa,
                        )
                    if updated:
                        if esc_broken_reason == "env_recovered":
                            _resolve_ops_recovery_for_run(
                                sr, run_id=row["run_id"], work_item_id=row.get("work_item_ref"),
                                reason="env_recovered",
                            )
                        close_rsn = f"requeued_{esc_broken_reason}"
                        try:
                            hitl.close_item(sr, item["id"], reason=close_rsn, by="autopilot")
                        except hitl.HitlError:
                            pass
                        else:
                            out["closed_questions"].append({
                                "id": item["id"],
                                "run_id": row["run_id"],
                                "reason": close_rsn,
                            })
                        wake.drop(sr, f"h4-recovery-{row['run_id']}")
                        out["requeued"].append({"run_id": row["run_id"], "reason": f"h4_recovery:{esc_broken_reason}"})
            continue
        rec_code = _h4_failure_code(item)
        if rec_code in _AUTO_ACCEPT_ENV_TRANSIENT_CODES:
            env_health_map = _probe_targets_env_health(sr, targets)
            if not env_health_map or any(v.get("status") != "ok" for v in env_health_map.values()):
                continue  # environment still blocked: do not churn H4 card
        if rec_code and rec_code in _H4_RECOVERABLE_CODES and row.get("status") in ("ready", "done"):
            if _effective_liveness(row) != "exited":
                continue
            # Only auto-requeue on `check_failed`/`review_must_fix` if auto_continue wasn't explicitly disabled
            # and the run's clone is intact and resumable (preventing duplicate H4 loops).
            if rec_code in _H4_CONTINUE_CODES:
                try:
                    ac_cfg = autopilot_config.load(sr).get("auto_continue") or {}
                except Exception:  # noqa: BLE001
                    ac_cfg = {}
                if ac_cfg.get("enabled") is False:
                    continue
                if ap.get("denials_gate_raised") or _head_code(row) is not None:
                    continue
                aa_enabled_for_repo = bool(targets and _auto_accept_policy_many(targets).get("enabled"))
                can_restart = False
                orig_prompt_path = ap.get("orig_prompt_file") or sa.get("prompt_file")
                if aa_enabled_for_repo and orig_prompt_path:
                    try:
                        cwd_val = sa.get("cwd")
                        wt_val = row.get("worktree")
                        cwd_ok = bool(cwd_val and wt_val and Path(cwd_val).samefile(wt_val))
                    except (TypeError, OSError, ValueError):
                        cwd_ok = False
                    if cwd_ok:
                        try:
                            pf = Path(orig_prompt_path)
                            can_restart = (
                                pf.is_file()
                                and not pf.is_symlink()
                                and bool(pf.read_text(encoding="utf-8").strip())
                            )
                        except (OSError, TypeError, ValueError):
                            can_restart = False
                if not (_session(row) or can_restart):
                    continue
            if ap.get("custody") not in ("abandoned", "releasing", "released", "stopped") and targets:
                all_present = all(
                    _branch_head_sha(t.get("repo"), t.get("branch")) is not None
                    for t in targets
                )
                if all_present:
                    next_sa = copy.deepcopy(sa)
                    next_ap = _ap(next_sa)
                    next_ap.pop("processed", None)
                    next_ap.pop("accepted", None)
                    next_ap.pop("pre_review", None)
                    next_ap.pop("review", None)
                    next_ap.pop("reviews", None)
                    next_ap.pop("safety_paths", None)
                    next_ap.pop("auto_accept", None)
                    next_ap["h4_recovery_requeued"] = True
                    target_status = "ready"
                    excluded_custody = ("abandoned", "releasing", "released", "stopped")
                    if row["status"] != target_status:
                        updated = store.transition(
                            row["run_id"], [row["status"]], target_status,
                            error_code=None, error_detail=None, start_args=next_sa,
                            exclude_custody=excluded_custody,
                        )
                    else:
                        updated = store.set_fields_if_custody_not(
                            row["run_id"], target_status, excluded_custody, start_args=next_sa,
                        )
                    if not updated:
                        continue
                    try:
                        hitl.close_item(sr, item["id"], reason="requeued_auto_recovery", by="autopilot")
                    except hitl.HitlError:
                        pass
                    else:
                        out["closed_questions"].append({
                            "id": item["id"],
                            "run_id": row["run_id"],
                            "reason": "requeued_auto_recovery",
                        })
                    wake.drop(sr, f"h4-recovery-{row['run_id']}")
                    out["requeued"].append({"run_id": row["run_id"], "reason": f"h4_recovery:{rec_code}"})

    # Auto-resolve open ops_recovery records when bound work_item_id resumes active progress or reaches done.
    try:
        open_ops = hitl.list_ops_recovery(sr, status="open")
    except Exception:  # noqa: BLE001
        open_ops = []
    if open_ops:
        for rec in open_ops:
            binding = rec.get("binding") or {}
            b_wi = binding.get("work_item_id")
            b_run = binding.get("run_id")
            rec_ts = _parse_iso_utc(rec.get("created_at"))
            resolve_reason: str | None = None
            if b_run:
                r = store.get_run(b_run)
                if r is not None:
                    rst = r.get("status")
                    r_ap = _ap(_sa(r))
                    if rst in ("queued", "running"):
                        resolve_reason = f"run_{rst}"
                    elif (
                        rst == "done"
                        and not (r_ap.get("prep") or r_ap.get("diagnose") or r_ap.get("repro"))
                        and (
                            r_ap.get("applied")
                            or r_ap.get("accepted")
                            or (
                                r_ap.get("cleaned")
                                and r.get("error_code") in (None, "", "nothing_to_do")
                                and not str(r.get("error_detail") or "").startswith("empty_worktree_cleaned")
                            )
                        )
                    ):
                        resolve_reason = "run_done"
                    elif (
                        rst == "ready"
                        and r_ap.get("processed") == "ready"
                        and isinstance(r_ap.get("auto_accept"), dict)
                        and r_ap["auto_accept"].get("escalated_reason")
                        and r_ap.get("custody") not in ("abandoned", "releasing", "released", "stopped")
                    ):
                        r_targets = _h4_target_entries(r, r_ap, resolve_repo=resolve_repo)
                        if r_targets:
                            if _all_branches_merged_into_base(r_targets):
                                resolve_reason = "already_merged"
                            elif (
                                _effective_liveness(r) == "exited"
                                and all(_branch_head_sha(t.get("repo"), t.get("branch")) is not None for t in r_targets)
                            ):
                                env_map = _probe_targets_env_health(sr, r_targets)
                                cur_gen = _delivery_generation(
                                    r_targets,
                                    h4_answer_id=_latest_h4_answer_id(sr, b_run),
                                    env_health_map=env_map,
                                )
                                can_break, esc_broken_reason = _should_break_escalation_latch(
                                    r_ap, current_generation=cur_gen, env_health_map=env_map,
                                )
                                if can_break and esc_broken_reason:
                                    next_sa = copy.deepcopy(_sa(r))
                                    next_ap = _ap(next_sa)
                                    next_ap.pop("processed", None)
                                    next_ap.pop("accepted", None)
                                    next_ap.pop("pre_review", None)
                                    next_ap.pop("review", None)
                                    next_ap.pop("reviews", None)
                                    next_ap.pop("safety_paths", None)
                                    next_ap.pop("auto_accept", None)
                                    excluded_custody = ("abandoned", "releasing", "released", "stopped")
                                    if store.set_fields_if_custody_not(
                                        b_run, "ready", excluded_custody, start_args=next_sa,
                                    ):
                                        resolve_reason = f"requeued_{esc_broken_reason}"
                                        _resolve_ops_recovery_for_run(sr, run_id=b_run, reason=resolve_reason)
                                        wake.drop(sr, f"h4-recovery-{b_run}")
                                        out["requeued"].append({
                                            "run_id": b_run,
                                            "reason": f"h4_recovery:{esc_broken_reason}",
                                        })
            if not resolve_reason and b_wi:
                for r in all_runs_by_wi.get(b_wi, ()):
                    if b_run and r.get("run_id") == b_run:
                        continue
                    r_ap = _ap(_sa(r))
                    if r_ap.get("prep") or r_ap.get("diagnose") or r_ap.get("repro"):
                        continue
                    rst = r.get("status")
                    if rst in ("queued", "running"):
                        resolve_reason = f"work_item_{rst}"
                        break
                    r_ts = _parse_iso_utc(r.get("updated_at") or r.get("created_at"))
                    is_newer = bool(rec_ts is None or (r_ts is not None and r_ts > rec_ts))
                    if rst == "done" and is_newer and (r_ap.get("applied") or r_ap.get("accepted")):
                        resolve_reason = "work_item_done"
                        break
                    r_created_ts = _parse_iso_utc(r.get("created_at"))
                    is_newer_created = bool(rec_ts is None or (r_created_ts is not None and r_created_ts > rec_ts))
                    if rst == "ready" and not r_ap.get("processed") and is_newer_created:
                        resolve_reason = "work_item_ready"
                        break
            if resolve_reason:
                try:
                    hitl.resolve_ops_recovery(sr, rec["id"], reason=resolve_reason, by="autopilot")
                except Exception:  # noqa: BLE001
                    pass


_RECONCILABLE_STALE_CODES = frozenset({"rebase_conflict", "review_malformed", "main_not_synced"})


_PROTECTED_ESCALATION_PREFIXES = (
    "hard_gate:",
    "post_merge_sha",
    "outcome_asks:",
    "gate_raised",
    "safety_path",
)


def _is_protected_escalated_reason(escalated_reason: Any) -> bool:
    if not escalated_reason:
        return False
    return str(escalated_reason).strip().startswith(_PROTECTED_ESCALATION_PREFIXES)


def _is_stale_escalated_reason(
    escalated_reason: str | None,
    rec_code: str | None,
    *,
    escalated_generation: str | None = None,
) -> bool:
    """True when a historical `escalated_reason` on `rec_code` was superseded by newer self-healing rules.

    Never returns True for genuine hard gates, post-merge failures, explicit human questions, or
    freshly latched `review_malformed` exhaustions that already carry `escalated_generation`."""
    if not rec_code or rec_code not in _RECONCILABLE_STALE_CODES:
        return False
    if rec_code in failure_triage.HARD_GATE_ERROR_CODES:
        return False
    if not escalated_reason:
        return not bool(escalated_generation)
    reason = str(escalated_reason).strip()
    if _is_protected_escalated_reason(reason):
        return False
    if reason in (f"non_retryable:{rec_code}", f"non_recoverable:{rec_code}"):
        return True
    if rec_code == "review_malformed" and reason == "fetch_retries_exhausted":
        return not bool(escalated_generation)
    if rec_code == "rebase_conflict" and reason in (
        "rebase_base_missing_target",
        "head_code:head_unreadable",
        "missing_session",
        "cwd_unreadable",
        "cwd_mismatch",
        "auto_continue_blocked",
    ):
        return True
    return False


def _auto_heal_main_not_synced(
    repo: str | Path,
    *,
    sr: Path | None = None,
) -> dict[str, Any]:
    """Safely fast-forward local `main` to `origin/main` when the checkout is on `main` and clean.

    - Equal to `origin/main`: `already_synced`.
    - Strictly behind `origin/main`: `git merge --ff-only FETCH_HEAD` under `self-apply.lock`.
    - Ahead of or diverged from `origin/main`: fails closed without pushing unreviewed or untested
      commits directly to `origin/main` (preserving AGENTS.md pre-merge check & review gates).
    Never touches dirty checkouts or non-`main` HEADs; never pushes or force-resets.
    """
    import self_apply as self_apply_mod

    repo_path = Path(repo)
    if not repo_path.is_dir():
        return {"ok": False, "code": "repo_missing", "detail": f"missing repo {repo_path}"}

    lock_path = _self_apply_lock_path(sr) if sr is not None else None

    def _verify_clean_main() -> dict[str, Any] | None:
        head = _git(repo_path, "symbolic-ref", "--short", "-q", "HEAD")
        if head is None or head.returncode != 0 or head.stdout.strip() != "main":
            return {"ok": False, "code": "main_not_checked_out", "detail": "checkout is not on main"}
        status = _git(repo_path, "status", "--porcelain")
        if status is None or status.returncode != 0 or status.stdout.strip():
            return {"ok": False, "code": "main_dirty", "detail": "checkout has uncommitted or untracked files"}
        return None

    with self_apply_mod._optional_lock(lock_path):
        problem = _verify_clean_main()
        if problem is not None:
            return problem
        fetched = _git(
            repo_path,
            "fetch",
            "--quiet",
            "--no-tags",
            "--no-recurse-submodules",
            "origin",
            "+refs/heads/main:refs/remotes/origin/main",
            timeout=120,
        )
        if fetched is None or fetched.returncode != 0:
            detail = (fetched.stderr or fetched.stdout or "fetch failed").strip()[:200] if fetched else "fetch failed"
            return {"ok": False, "code": "fetch_failed", "detail": detail}
        main_res = _git(repo_path, "rev-parse", "refs/heads/main")
        orig_res = _git(repo_path, "rev-parse", "FETCH_HEAD")
        if main_res is None or main_res.returncode != 0 or orig_res is None or orig_res.returncode != 0:
            return {"ok": False, "code": "main_not_synced", "detail": "cannot resolve main or FETCH_HEAD"}
        main_sha = main_res.stdout.strip()
        origin_sha = orig_res.stdout.strip()
        if main_sha == origin_sha:
            return {"ok": True, "action": "already_synced", "sha": main_sha}
        behind = _git(repo_path, "merge-base", "--is-ancestor", main_sha, origin_sha)
        if behind is not None and behind.returncode == 0:
            ff = _git(repo_path, "merge", "--ff-only", origin_sha)
            if ff is None or ff.returncode != 0:
                return {"ok": False, "code": "main_not_synced", "detail": "ff-only sync failed"}
            return {"ok": True, "action": "ff_only", "sha": origin_sha}
        ahead = _git(repo_path, "merge-base", "--is-ancestor", origin_sha, main_sha)
        if ahead is not None and ahead.returncode == 0:
            return {
                "ok": False,
                "code": "main_ahead_requires_human",
                "detail": "local main is ahead of origin/main; verify and push manually rather than auto-pushing unreviewed commits",
                "main_sha": main_sha,
            }
        return {
            "ok": False,
            "code": "main_diverged_requires_human",
            "detail": "local main diverged from origin/main; reconcile and verify before pushing",
            "main_sha": main_sha,
        }


def _reconcile_historical_stalls(
    sr: Path,
    store: RunStore,
    cfg: dict | None,
    out: dict,
    now: dt.datetime,
    resolve_repo: Callable[[str], Path | None] | None = None,
    just_opened: set[str] | None = None,
) -> None:
    """Deterministic reconciler for historical stalled runs and orphaned `superseded` H4 items.

    1. Re-evaluates open non-hard-gate H4 items with stale `escalated_reason` (`rebase_conflict`,
       `review_malformed`, `main_not_synced`) against current auto-recovery rules, recreating a clean
       worktree from the branch if needed (bounded to 1 reconciliation per `(code, branch_head)`).
    2. Catches closed `superseded` H4 items that have no open H4 and no active/newer successor run
       while their unmerged branch is still live, re-entering evaluation cleanly.
    NEVER auto-approves, closes, or bypasses `hard_gate` or post-merge H4 items.
    """
    opened_this_tick = set(just_opened or ())
    excluded_custody = ("abandoned", "releasing", "released", "stopped")
    all_h4 = [
        i for i in hitl.list_items(sr, status=None, include_notices=False)
        if _is_h4_hitl_item(i)
    ]
    all_open_h4 = [i for i in all_h4 if i.get("status") == "open"]
    open_h4_run_ids = {str((i.get("origin") or {}).get("run_id") or "") for i in all_open_h4}
    _run_wi_cache: dict[str, str | None] = {}

    def _h4_wi(item: dict) -> str | None:
        h_wi = (item.get("binding") or {}).get("work_item_id") or (item.get("origin") or {}).get("work_item")
        if h_wi:
            return str(h_wi)
        origin = item.get("origin") or {}
        if origin.get("kind") == "run" and origin.get("run_id"):
            hrid = str(origin["run_id"])
            if hrid not in _run_wi_cache:
                r = store.get_run(hrid)
                _run_wi_cache[hrid] = str(r["work_item_ref"]) if r and r.get("work_item_ref") else None
            return _run_wi_cache[hrid]
        return None

    open_h4_wis = {w for i in all_open_h4 if (w := _h4_wi(i))}

    def _try_heal_main_not_synced(
        row: dict,
        sa: dict,
        ap: dict,
        targets: list[dict],
        *,
        cur_head: str,
    ) -> bool:
        rid_h = row["run_id"]
        main_shas = ",".join(_branch_head_sha(t.get("repo"), "main") or "" for t in targets)
        fail_marker = f"{cur_head}|{main_shas}"
        if (ap.get("reconciler_attempts") or {}).get("main_not_synced_failed") == fail_marker:
            return False
        for t in targets:
            res = _auto_heal_main_not_synced(t["repo"], sr=sr)
            if not res.get("ok"):
                out["warnings"].append(
                    f"{rid_h}: main_not_synced auto-heal skipped ({res.get('code')}: {res.get('detail')})"
                )
                if res.get("code") in (
                    "main_ahead_requires_human",
                    "main_diverged_requires_human",
                    "main_dirty",
                    "main_not_checked_out",
                ):
                    next_sa_fail = copy.deepcopy(sa)
                    next_ap_fail = _ap(next_sa_fail)
                    attempts = dict(next_ap_fail.get("reconciler_attempts") or {})
                    attempts["main_not_synced_failed"] = fail_marker
                    next_ap_fail["reconciler_attempts"] = attempts
                    store.set_fields_if_custody_not(rid_h, row["status"], excluded_custody, start_args=next_sa_fail)
                return False
        return True

    def _requeue_rebase_conflict(
        row: dict,
        sa: dict,
        ap: dict,
        targets: list[dict],
        *,
        attempt_key: str,
        cur_head: str,
        detail: str,
        h4_to_close: dict | None,
    ) -> bool:
        next_sa = copy.deepcopy(sa)
        next_ap = _ap(next_sa)
        ensured = _ensure_branch_workspace(sr, row, next_sa, next_ap, targets, tag="rc")
        if ensured is None:
            return False
        new_wt, cloned_entries, recreated = ensured
        for entry in cloned_entries:
            prep_err = _prepare_rebase_base_ref(
                entry["clone"],
                entry["repo"],
                base_branch=str(entry.get("base_branch") or next_ap.get("base_branch") or "").strip(),
            )
            if prep_err is not None:
                if recreated and _inside(sr, new_wt):
                    shutil.rmtree(new_wt, ignore_errors=True)
                return False
        guidance = _auto_accept_continue_prompt(
            {"code": "rebase_conflict", "detail": detail}, 1, 3,
        )
        orig_task = _original_task_prompt(sa, ap, row)
        if sa.get("prompt_file") and "orig_prompt_file" not in next_ap:
            next_ap["orig_prompt_file"] = sa["prompt_file"]
        prompt_text = _resume_text(next_ap, RESUME_PREAMBLE, orig_task, guidance)
        prompt_path = _prompt_file(sr, f"{row['run_id']}-reconcile-rc", prompt_text)
        next_sa["sandbox"] = bool((cfg or {}).get("sandbox", False))
        next_sa.pop("session_id", None)
        attempts = dict(ap.get("reconciler_attempts") or {})
        attempts[attempt_key] = cur_head
        next_ap["reconciler_attempts"] = attempts
        next_ap["last_continue_reason"] = "rebase_conflict"
        next_ap["allow_rebase_update"] = True
        next_ap["resume"] = {"prompt_file": prompt_path, "reason": "restart", "auto_continue": True}
        for stale_key in (
            "processed", "accepted", "pre_review", "review", "reviews", "safety_paths", "auto_accept",
            "auto_continue_attempts", "auto_continue_stopped", "auto_continue_blocked_reason",
            "auto_continue_not_resumable", "auto_continue_history", "h4_recovery_requeued",
            "cleaned", "save", "hold_messages",
        ):
            next_ap.pop(stale_key, None)
        ok = store.transition(
            row["run_id"],
            [row["status"]],
            "queued",
            worktree=new_wt,
            session_id=None,
            error_code=None,
            error_detail=None,
            wait_reason=None,
            resume_after=None,
            start_args=next_sa,
            exclude_custody=excluded_custody,
        )
        if not ok:
            if recreated and _inside(sr, new_wt):
                shutil.rmtree(new_wt, ignore_errors=True)
            return False
        if h4_to_close is not None:
            try:
                hitl.close_item(sr, h4_to_close["id"], reason="requeued_auto_recovery", by="autopilot", now=now)
                out["closed_questions"].append({
                    "id": h4_to_close["id"],
                    "run_id": row["run_id"],
                    "reason": "requeued_auto_recovery",
                })
            except hitl.HitlError:
                pass
        wake.drop(sr, f"reconcile-{row['run_id']}")
        out["reconciled"].append({
            "run_id": row["run_id"],
            "reason": attempt_key,
            "action": "requeued_rebase_conflict",
            "worktree_recreated": recreated,
        })
        out["requeued"].append({"run_id": row["run_id"], "reason": f"reconcile:{attempt_key}"})
        return True

    def _requeue_ready_eval(
        row: dict,
        sa: dict,
        ap: dict,
        *,
        attempt_key: str,
        cur_head: str,
        h4_to_close: dict | None,
    ) -> bool:
        next_sa = copy.deepcopy(sa)
        next_ap = _ap(next_sa)
        attempts = dict(ap.get("reconciler_attempts") or {})
        attempts[attempt_key] = cur_head
        next_ap["reconciler_attempts"] = attempts
        next_ap["h4_recovery_requeued"] = True
        for stale_key in (
            "processed", "accepted", "pre_review", "review", "reviews", "safety_paths", "auto_accept",
            "auto_continue_not_resumable", "auto_continue_blocked_reason",
        ):
            next_ap.pop(stale_key, None)
        if row["status"] != "ready":
            ok = store.transition(
                row["run_id"],
                [row["status"]],
                "ready",
                error_code=None,
                error_detail=None,
                start_args=next_sa,
                exclude_custody=excluded_custody,
            )
        else:
            ok = store.set_fields_if_custody_not(
                row["run_id"], "ready", excluded_custody, start_args=next_sa,
            )
        if not ok:
            return False
        if h4_to_close is not None:
            try:
                hitl.close_item(sr, h4_to_close["id"], reason="requeued_auto_recovery", by="autopilot", now=now)
                out["closed_questions"].append({
                    "id": h4_to_close["id"],
                    "run_id": row["run_id"],
                    "reason": "requeued_auto_recovery",
                })
            except hitl.HitlError:
                pass
        wake.drop(sr, f"reconcile-{row['run_id']}")
        out["reconciled"].append({
            "run_id": row["run_id"],
            "reason": attempt_key,
            "action": "requeued_ready",
        })
        out["requeued"].append({"run_id": row["run_id"], "reason": f"reconcile:{attempt_key}"})
        return True

    auto_continue_enabled, _auto_continue_max = _auto_continue_settings(cfg)
    # Pass 1: Re-evaluate open non-protected H4 items with stale escalated_reason or missing worktree.
    for item in all_open_h4:
        if item["id"] in opened_this_tick or _is_protected_h4(item):
            continue
        origin = item.get("origin") or {}
        rid = origin.get("run_id")
        if not rid:
            continue
        row = store.get_run(rid)
        if row is None or row.get("status") not in ("ready", "done"):
            continue
        sa = _sa(row)
        ap = _ap(sa)
        if (ap.get("custody") in excluded_custody
                or ap.get("self_apply_pending")
                or ap.get("denials_gate_raised")
                or _effective_liveness(row) != "exited"):
            continue
        rec_code = _h4_failure_code(item)
        if rec_code not in _RECONCILABLE_STALE_CODES:
            continue
        aa_state_row = ap.get("auto_accept") or {}
        escalated_reason = aa_state_row.get("escalated_reason")
        if not _is_stale_escalated_reason(
            escalated_reason,
            rec_code,
            escalated_generation=aa_state_row.get("escalated_generation"),
        ):
            continue
        targets = _h4_target_entries(row, ap, resolve_repo=resolve_repo)
        if not targets or _all_branches_merged_into_base(targets):
            continue
        if not all(_branch_head_sha(t.get("repo"), t.get("branch")) is not None for t in targets):
            continue
        cur_head = _branch_heads_binding(targets) or ""
        if (ap.get("reconciler_attempts") or {}).get(rec_code) == cur_head:
            continue
        if rec_code == "rebase_conflict":
            if not auto_continue_enabled:
                continue
            _requeue_rebase_conflict(
                row, sa, ap, targets,
                attempt_key=rec_code, cur_head=cur_head,
                detail=str(item.get("body") or ""), h4_to_close=item,
            )
        elif rec_code == "main_not_synced":
            if _try_heal_main_not_synced(row, sa, ap, targets, cur_head=cur_head):
                _requeue_ready_eval(
                    row, sa, ap, attempt_key=rec_code, cur_head=cur_head, h4_to_close=item,
                )
        elif rec_code == "review_malformed":
            _requeue_ready_eval(
                row, sa, ap, attempt_key=rec_code, cur_head=cur_head, h4_to_close=item,
            )

    # Pass 2: Catch closed `superseded` H4 items with no active/newer successor run and a live unmerged branch.
    all_runs_by_wi: dict[str, list[dict]] = {}
    for st in ("queued", "running", "ready", "manual", "waiting", "interrupted", "done"):
        for r in _rows(store, st):
            wi = r.get("work_item_ref")
            if wi:
                all_runs_by_wi.setdefault(wi, []).append(r)

    h4_by_run: dict[str, list[dict]] = {}
    h4_by_wi: dict[str, list[dict]] = {}
    for h in all_h4:
        origin = h.get("origin") or {}
        if origin.get("kind") == "run" and origin.get("run_id"):
            h4_by_run.setdefault(str(origin["run_id"]), []).append(h)
        h_wi = _h4_wi(h)
        if h_wi:
            h4_by_wi.setdefault(h_wi, []).append(h)

    def _h4_sort_key(h: dict) -> tuple[str, str, str]:
        return (str(h.get("created_at") or ""), str(h.get("updated_at") or ""), str(h.get("id") or ""))

    for rid, run_h4s in h4_by_run.items():
        if rid in open_h4_run_ids:
            continue
        if any(_is_protected_h4(h) for h in run_h4s):
            continue
        # Never resurrect a run that already has a non-superseded closed H4 (e.g. answered accept/rework or already_merged).
        if any(h.get("status") == "closed" and h.get("close_reason") != "superseded" for h in run_h4s):
            continue
        run_h4s_sorted = sorted(run_h4s, key=_h4_sort_key)
        sup_item = run_h4s_sorted[-1]
        if sup_item.get("status") != "closed" or sup_item.get("close_reason") != "superseded":
            continue
        row = store.get_run(rid)
        if row is None or row.get("status") != "ready":
            continue
        sa = _sa(row)
        ap = _ap(sa)
        if (ap.get("processed") != "ready"
                or ap.get("custody") in excluded_custody
                or ap.get("self_apply_pending")
                or ap.get("applied")
                or ap.get("accepted")
                or ap.get("denials_gate_raised")
                or _is_protected_escalated_reason((ap.get("auto_accept") or {}).get("escalated_reason"))
                or _effective_liveness(row) != "exited"):
            continue
        if _has_pending_h4_rework(sr, row):
            continue
        wi = row.get("work_item_ref")
        if wi and wi in open_h4_wis:
            continue
        if wi:
            sup_key = _h4_sort_key(sup_item)
            # If another H4 for the same work_item was answered or settled at/after this superseded card, skip.
            if any(
                _is_protected_h4(h)
                or (
                    h.get("status") == "closed"
                    and h.get("close_reason") in ("answered", "already_merged")
                    and _h4_sort_key(h) >= sup_key
                )
                for h in h4_by_wi.get(str(wi), ())
            ):
                continue
            src_created = str(row.get("created_at") or "")
            src_dt = _parse_iso_utc(src_created)
            has_successor = False
            for other in all_runs_by_wi.get(wi, ()):
                if other["run_id"] == rid:
                    continue
                o_ap = _ap(_sa(other))
                if o_ap.get("prep") or o_ap.get("repro") or o_ap.get("diagnose"):
                    continue
                if other.get("status") in ("queued", "running", "waiting", "interrupted"):
                    has_successor = True
                    break
                if o_ap.get("applied") or o_ap.get("accepted") or o_ap.get("custody") in ("releasing", "released"):
                    has_successor = True
                    break
                if other.get("status") == "ready" and o_ap.get("custody") not in excluded_custody:
                    if (
                        o_ap.get("self_apply_pending")
                        or not o_ap.get("processed")
                        or bool((o_ap.get("auto_accept") or {}).get("next_retry_at"))
                    ):
                        has_successor = True
                        break
                    other_dt = _parse_iso_utc(other.get("created_at"))
                    if src_dt is not None and other_dt is not None and other_dt > src_dt:
                        has_successor = True
                        break
                if src_created and _is_progressed_sibling(
                    other, src_run_id=rid, src_created=src_created, src_status="ready",
                ):
                    has_successor = True
                    break
            if has_successor:
                continue
        targets = _h4_target_entries(row, ap, resolve_repo=resolve_repo)
        if not targets or _all_branches_merged_into_base(targets):
            continue
        if not all(_branch_head_sha(t.get("repo"), t.get("branch")) is not None for t in targets):
            continue
        cur_head = _branch_heads_binding(targets) or ""
        if (ap.get("reconciler_attempts") or {}).get("superseded_orphan") == cur_head:
            continue
        rec_code = _h4_failure_code(sup_item)
        if rec_code == "rebase_conflict":
            if not auto_continue_enabled:
                continue
            _requeue_rebase_conflict(
                row, sa, ap, targets,
                attempt_key="superseded_orphan", cur_head=cur_head,
                detail=str(sup_item.get("body") or ""), h4_to_close=None,
            )
        elif rec_code == "main_not_synced":
            if _try_heal_main_not_synced(row, sa, ap, targets, cur_head=cur_head):
                _requeue_ready_eval(
                    row, sa, ap, attempt_key="superseded_orphan", cur_head=cur_head, h4_to_close=None,
                )
        else:
            _requeue_ready_eval(
                row, sa, ap, attempt_key="superseded_orphan", cur_head=cur_head, h4_to_close=None,
            )


def _messages(sr: Path, store: RunStore, out: dict, run_ids: list[str] | set[str] | None = None) -> bool:
    """Queued `run send` messages -> `queued` with them as the resume prompt (launched after admission).

    Only a row that has stopped and has an exited process takes them (one writer per session). Not
    taken here: quota waits (`quota_runs`'), human waits (the person answers through `hitl answer`),
    interrupted rows (`_interrupted` adds the messages to its crash resume, under its attempt cap)
    and rows whose delivery failed before (`hold_messages`; `run retry` clears that). A row whose
    worktree HEAD is not on its branch keeps its messages. The files stay until its agent
    has started (`_settle_messages`).
    """
    for status in ("waiting", "ready", "manual"):
        for row in _target_rows(store, status, run_ids):
            if status == "waiting" and row.get("wait_reason") in (*TIMED_WAITS, "human", EXTERNAL_WAIT_REASON):
                continue
            sa = _sa(row)
            ap = _ap(sa)
            if ap.get("hold_messages") or ap.get("self_apply_pending") or ap.get("custody") in ("abandoned", "releasing", "released") or _effective_liveness(row) != "exited":
                continue
            msgs = _queued_messages(sr, row["run_id"])
            if not msgs:
                continue
            code = _head_code(row)
            if code:
                out["held_messages"].append({"run_id": row["run_id"], "code": code})
                continue
            reason = "follow_up" if status == "ready" or ap.get("follow_up") else "message"
            ap["resume"] = {"prompt_file": _prompt_file(sr, f"{row['run_id']}-message",
                                                        _resume_text(ap, *(t for _p, t in msgs))),
                            "reason": reason, "messages": [str(p) for p, _t in msgs]}
            ap.pop("processed", None)
            ap.pop("denials_gate_raised", None)
            ap.pop("accepted", None)
            ap.pop("pre_review", None)
            ap.pop("review", None)
            ap.pop("reviews", None)
            ap.pop("auto_accept", None)
            ap.pop("auto_continue_not_resumable", None)
            if store.transition(row["run_id"], [status], "queued", wait_reason=None, start_args=sa,
                                exclude_custody=("abandoned", "releasing", "released")):
                out["messages"].append({"run_id": row["run_id"], "count": len(msgs)})
    return True


def _settle_messages(sr: Path, store: RunStore, out: dict) -> None:
    """Delete the message files of a resume that reached the run (`_delivered`). Otherwise a stopped row
    keeps them and is held: nothing re-delivers them until `run retry`, so a failing launch cannot loop.
    The owner's answers are kept until the execution has ended, and go along again after a crash."""
    for status in ("queued", "running", "waiting", "interrupted", "ready", "manual"):
        for row in _rows(store, status):
            sa = _sa(row)
            ap = _ap(sa)
            paths = ap.get("delivering")
            if ap.get("hold_messages") and status != "manual" and _agent_ran(row):
                # A later launch reached the agent: the held messages are deliverable again. Not on a
                # manual row, whose pid may be of the execution before the hold.
                ap.pop("hold_messages")
                store.set_fields(row["run_id"], start_args=sa)
            if not paths:
                continue
            answers = [p for p in paths if Path(p).name.startswith(ANSWER_FILE)]
            if status == "waiting" and row.get("wait_reason") == "environment":
                # The host turned the launch down before any work. The relaunch uses the same prompt file, which
                # already holds the messages: `delivering` stays until that launch ends, then settles as usual.
                continue
            if not _delivered(row, _outcome(sr, row)):
                if status in ("queued", "running"):
                    continue  # the agent has not started yet
                ap["hold_messages"] = True
                out["held_messages"].append({"run_id": row["run_id"], "code": "not_delivered"})
            else:
                keep = answers if status in ("queued", "running", "interrupted") else []
                for path in (p for p in paths if p not in keep):
                    try:
                        Path(path).unlink()
                    except OSError:
                        pass
                if keep and status != "interrupted":
                    if keep != paths:
                        ap["delivering"] = keep
                        store.set_fields(row["run_id"], start_args=sa)
                    continue
            ap.pop("delivering", None)
            store.set_fields(row["run_id"], start_args=sa)



# -- launching -------------------------------------------------------------------------------


def default_launcher(sr: Path) -> Callable[[list[str], str], int]:
    """Start `delivery.py <args>` detached in its own session; stdout and stderr go to a log."""
    def launch(args: list[str], name: str) -> int:
        logs = _private_dir(ap_dir(sr) / "logs")
        env = {**os.environ, "LOOME_STATE_ROOT": str(sr), "PYTHONDONTWRITEBYTECODE": "1"}
        if not env.get("LOOME_TEST_JOBS", "").strip():
            env["LOOME_TEST_JOBS"] = "4"
        with open(logs / f"{name}.log", "ab") as log:
            cmd = _wrap_background_cmd([sys.executable, "-B", str(HERE / "delivery.py"), *args])
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=log,
                stderr=log, start_new_session=True,
                env=env)
        return proc.pid
    return launch


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.") or "item"


def _remote_base(repo: Path) -> str:
    """The commit of the remote default branch, fetched alone (no tags, submodules or other refspecs, so nothing
    unrelated can fail it). The branch is chosen as before: the one the local `origin/HEAD` names, else the
    remote's own default (`ls-remote --symref`), else `main`, else `master`. A repository with an origin whose
    remote cannot be read or fetched is `fetch_failed` (a stale ref is the wrong base); one with no origin falls
    back to the refs it has. All network calls together stay within 120 seconds; a branch of the local `origin/HEAD` that the remote no longer has gives way to the remote's own default. The local branches of the real
    repository are never the base."""
    has_origin = _git(repo, "remote", "get-url", "origin")
    refs: tuple[str, ...] = ("refs/remotes/origin/HEAD", "refs/remotes/origin/main", "refs/remotes/origin/master")
    if has_origin is not None and has_origin.returncode == 0:
        end = time.monotonic() + 120
        left = lambda: max(1, int(end - time.monotonic()))  # noqa: E731
        prefix = "refs/remotes/origin/"

        def fetch(name: str) -> bool:
            done = _git(repo, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "origin",
                        f"+refs/heads/{name}:refs/remotes/origin/{name}", timeout=left())
            return done is not None and done.returncode == 0

        def listing(*extra: str) -> tuple[str | None, set[str]]:
            """(the remote's own default branch, the ref names it listed). A remote that does not answer is
            `fetch_failed`; one that answered without a name is told by the empty result."""
            got = _git(repo, "ls-remote", "--symref", "origin", "HEAD", "refs/heads/main", "refs/heads/master",
                       *extra, timeout=left())
            if got is None or got.returncode != 0:
                raise AutopilotError("git ls-remote failed; the remote ref may be stale", "fetch_failed")
            lines = got.stdout.splitlines()
            names = {parts[1] for parts in (ln.split("\t") for ln in lines) if len(parts) == 2}
            symref = next((ln[len("ref: refs/heads/"):].split("\t")[0] for ln in lines
                           if ln.startswith("ref: refs/heads/")), None)
            if symref and "HEAD" in names:  # an unborn HEAD names no branch
                return symref, names
            return next((b for b in ("main", "master") if f"refs/heads/{b}" in names), None), names

        local = _git(repo, "symbolic-ref", "-q", "refs/remotes/origin/HEAD")
        branch = None
        if local is not None and local.returncode == 0 and local.stdout.strip().startswith(prefix):
            branch = local.stdout.strip()[len(prefix):]
            if not fetch(branch):
                # Why: the remote answered without the branch (it is gone: use the remote's default), or it did not
                # answer / still lists the branch (a real failure).
                default, names = listing(f"refs/heads/{branch}")
                if f"refs/heads/{branch}" in names:
                    raise AutopilotError("git fetch failed; the remote ref may be stale", "fetch_failed")
                branch = default
                if branch is not None and not fetch(branch):
                    raise AutopilotError("git fetch failed; the remote ref may be stale", "fetch_failed")
        else:
            branch, _names = listing()
            if branch is not None and not fetch(branch):
                raise AutopilotError("git fetch failed; the remote ref may be stale", "fetch_failed")
        if branch is None:
            raise AutopilotError("the repository has no resolvable remote default branch", "no_remote_branch")
        refs = (f"refs/remotes/origin/{branch}",)
    for ref in refs:
        proc = _git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    raise AutopilotError("the repository has no resolvable remote default branch", "no_remote_branch")


SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_BRANCH_TEXT_RE = re.compile(
    r"(?<![A-Za-z0-9._/-])((?:feature|feat|fix|bugfix|hotfix|release|proto)/[A-Za-z0-9][A-Za-z0-9._/-]*)"
)
_FILE_EXT_RE = re.compile(r"\.(?:tsx?|jsx?|py|md|less|css|scss|json|java|sql|yml|yaml|html|svg|png)$", re.I)


def is_safe_branch_name(name: Any) -> bool:
    """True when `name` is a single safe Git branch name (no globs, `..`, `@{`, `//`, leading `-`/`.`)."""
    if not isinstance(name, str) or not name or len(name) > 128:
        return False
    if any(ch in name for ch in "*?[\\~^: ") or ".." in name or "//" in name or "@{" in name:
        return False
    if name.endswith(("/", ".", ".lock")):
        return False
    if any(not seg or seg.startswith(".") or seg.endswith(".lock") for seg in name.split("/")):
        return False
    return bool(SAFE_BRANCH_RE.fullmatch(name))


def _item_type(item: dict | None) -> str | None:
    """Return the semantic work_item type (`epic|feature|bug|improvement|chore|task`)."""
    if not isinstance(item, dict):
        return None
    t = item.get("type")
    if isinstance(t, str) and t:
        return t
    k = item.get("kind")
    if isinstance(k, str) and k and k != "work_item":
        return k
    return None


def _extract_item_branches(item: dict | None, known_branches: Iterable[str] = ()) -> list[str]:
    """Extract explicit safe branch names referenced by `item` (`branch`, `title`, `summary`, `legacy`)."""
    if not isinstance(item, dict):
        return []
    found: list[str] = []
    known_list = list(known_branches)
    known_set = set(known_list)

    def add(b: str) -> None:
        if is_safe_branch_name(b) and b not in found:
            found.append(b)

    if item.get("branch"):
        add(str(item["branch"]).strip())
    for leg in (item.get("legacy") or []):
        if isinstance(leg, str) and leg.strip():
            leg_slug = _slug(leg.strip())
            for cand in (f"autopilot/{leg_slug}", f"autopilot/repro-{leg_slug}"):
                if cand in known_set:
                    add(cand)
    text = "\n".join(str(item.get(k) or "") for k in ("title", "summary") if item.get(k))
    if not text:
        return found
    for b in known_list:
        if not is_safe_branch_name(b):
            continue
        if re.search(rf"(?<![A-Za-z0-9._/-]){re.escape(b)}(?![A-Za-z0-9._/-])", text):
            add(b)
    for m in _BRANCH_TEXT_RE.findall(text):
        cand = m.rstrip("./")
        if not _FILE_EXT_RE.search(cand):
            add(cand)
    return found


def _fetch_extra_branches(repo: Path, extra_branches: list[str]) -> dict[str, tuple[str, str]]:
    """Best-effort fetch of active requirement branches into `<repo>/refs/remotes/origin/<b>`, returning
    `{branch: (src_ref_in_real_repo, commit_sha)}` for every branch resolvable in `<repo>`."""
    candidates = [b for b in dict.fromkeys(extra_branches) if is_safe_branch_name(b)]
    if not candidates:
        return {}
    has_origin = _git(repo, "remote", "get-url", "origin")
    origin_ok = has_origin is not None and has_origin.returncode == 0
    origin_listed: set[str] | None = None
    if origin_ok:
        end = time.monotonic() + 120
        left = lambda: max(1, int(end - time.monotonic()))  # noqa: E731
        refs_q = [f"refs/heads/{b}" for b in candidates]
        listed = _git(repo, "ls-remote", "origin", *refs_q, timeout=left())
        if listed is not None and listed.returncode == 0:
            origin_listed = set()
            for ln in listed.stdout.splitlines():
                parts = ln.split("\t")
                if len(parts) == 2 and parts[1].startswith("refs/heads/"):
                    origin_listed.add(parts[1][len("refs/heads/"):])
            to_fetch = [b for b in candidates if b in origin_listed]
            if to_fetch:
                specs = [f"+refs/heads/{b}:refs/remotes/origin/{b}" for b in to_fetch]
                batch = _git(repo, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "origin",
                             *specs, timeout=left())
                if batch is None or batch.returncode != 0:
                    for b in to_fetch:
                        if left() <= 1:
                            break
                        _git(repo, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "origin",
                             f"+refs/heads/{b}:refs/remotes/origin/{b}", timeout=left())
    resolved: dict[str, tuple[str, str]] = {}
    for b in candidates:
        # When ls-remote succeeded and omitted `b`, skip potentially stale refs/remotes/origin/<b>.
        refs_to_try = (
            [f"refs/remotes/origin/{b}", f"refs/heads/{b}"]
            if (origin_listed is None or b in origin_listed)
            else [f"refs/heads/{b}"]
        )
        for ref in refs_to_try:
            proc = _git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
            if proc is not None and proc.returncode == 0 and proc.stdout.strip():
                resolved[b] = (ref, proc.stdout.strip())
                break
    return resolved


def _select_target_branch(item: dict | None, resolved: dict[str, tuple[str, str]]) -> str | None:
    """Pick a materialized feature branch as the base when `item` explicitly mentions it or has a single
    unambiguous linked requirement branch; else None (default branch)."""
    if not resolved:
        return None
    for b in _extract_item_branches(item, resolved.keys()):
        if b in resolved:
            return b
    req_matches = list(dict.fromkeys(
        b for b in ((item or {}).get("requirement_branches") or []) if b in resolved
    ))
    if len(req_matches) == 1:
        return req_matches[0]
    return None


def _clone_checked(c: "_Ctx", repo: Path, path: Path, branch: str, *,
                   extra_branches: Iterable[str] = (), item: dict | None = None,
                   info_out: dict | None = None) -> str:
    """`_clone_run_dir`, but a repository whose fetch failed is not tried again before its back-off ends
    (`env_health`, scope `fetch:<repo>`), and a working fetch clears the record. A health-store error never
    fails the work."""
    scope = f"fetch:{repo}"

    def safe(fn, *args):
        try:
            return fn(*args)
        except Exception:  # noqa: BLE001
            return None

    if safe(env_health.blocked, c.sr, scope, c.now):
        raise AutopilotError("git fetch failed lately; backing off", "fetch_failed")
    try:
        base = _clone_run_dir(repo, path, branch, extra_branches=extra_branches, item=item, info_out=info_out)
    except AutopilotError as exc:
        if exc.code == "fetch_failed":
            safe(env_health.report, c.sr, scope, "transient", "fetch_failed", "check", c.now, c.sched_cfg)
        raise
    safe(env_health.clear, c.sr, scope)
    return base


def _rmtree_force(path: Path) -> None:
    """Remove `path` recursively, adding owner permissions on unwritable dirs before retrying."""
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or not path.is_dir():
        path.unlink()
        return

    def _on_error(func: Any, target: str, _exc: Any) -> None:
        try:
            if os.path.abspath(target) != os.path.abspath(str(path)):
                parent = os.path.dirname(target)
                if parent and os.path.exists(parent) and not os.path.islink(parent):
                    pst = os.lstat(parent)
                    if (pst.st_mode & stat.S_IRWXU) != stat.S_IRWXU:
                        os.chmod(parent, stat.S_IMODE(pst.st_mode) | stat.S_IRWXU)
            if not os.path.islink(target):
                st = os.lstat(target)
                if stat.S_ISDIR(st.st_mode):
                    os.chmod(target, stat.S_IMODE(st.st_mode) | stat.S_IRWXU)
        except OSError:
            pass
        if func in (os.unlink, os.remove, os.rmdir):
            func(target)

    kw = {"onexc": _on_error} if sys.version_info >= (3, 12) else {"onerror": _on_error}
    for attempt in range(4):
        try:
            shutil.rmtree(path, **kw)
        except OSError:
            if attempt == 3 or (not path.exists() and not path.is_symlink()):
                raise
        if not path.exists() and not path.is_symlink():
            return
    if path.exists() or path.is_symlink():
        raise OSError(f"failed to remove {path}")


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _cow_clone_dir(repo: Path, path: Path) -> bool:
    """Clone `repo` via `--local` hardlinks and CoW-copy `.git/objects` in one `/bin/cp -c -R -p` pass."""
    def _cleanup() -> None:
        try:
            _rmtree_force(path)
        except OSError:
            pass

    try:
        proc = subprocess.run(
            ["git", "clone", "-q", "--local", "--no-checkout", str(repo), str(path)],
            capture_output=True, text=True, timeout=600,
        )
    except (OSError, subprocess.SubprocessError):
        proc = None
    if proc is None or proc.returncode != 0:
        _cleanup()
        return False
    objects_dir = path / ".git" / "objects"
    if objects_dir.is_symlink() or not objects_dir.is_dir():
        _cleanup()
        return False
    pid = os.getpid()
    tmp_objects = objects_dir.with_name(f"objects.cow.{pid}.tmp")
    old_objects = objects_dir.with_name(f"objects.old.{pid}.tmp")
    try:
        _rmtree_force(tmp_objects)
        _rmtree_force(old_objects)
        cp = subprocess.run(
            ["/bin/cp", "-c", "-R", "-p", "--", str(objects_dir), str(tmp_objects)],
            capture_output=True, text=True, timeout=600,
        )
        if cp.returncode != 0:
            _cleanup()
            return False
        for root, _dirs, files in os.walk(tmp_objects, onerror=_raise_walk_error, followlinks=False):
            root_path = Path(root)
            for name in files:
                fpath = root_path / name
                st = os.lstat(fpath)
                if stat.S_ISREG(st.st_mode) and st.st_nlink != 1:
                    _cleanup()
                    return False
        os.replace(objects_dir, old_objects)
        os.replace(tmp_objects, objects_dir)
        _rmtree_force(old_objects)
    except (OSError, subprocess.SubprocessError):
        try:
            _rmtree_force(tmp_objects)
        except OSError:
            pass
        try:
            _rmtree_force(old_objects)
        except OSError:
            pass
        _cleanup()
        return False
    return True


def _clone_local_no_hardlinks(repo: Path, path: Path) -> None:
    """Clone `repo` into `path` with `--no-checkout` and every `.git/objects` regular file unshared (`st_nlink == 1`)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin" and _cow_clone_dir(repo, path):
        return
    if path.exists() or path.is_symlink():
        try:
            _rmtree_force(path)
        except OSError as exc:
            raise AutopilotError("git clone failed", "clone_failed") from exc
    if path.exists() or path.is_symlink():
        raise AutopilotError("git clone failed", "clone_failed")
    try:
        proc = subprocess.run(["git", "clone", "-q", "--local", "--no-hardlinks", "--no-checkout", str(repo), str(path)],
                              capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError):
        proc = None
    if proc is None or proc.returncode != 0:
        try:
            _rmtree_force(path)
        except OSError:
            pass
        raise AutopilotError("git clone failed", "clone_failed")


def _clone_run_dir(repo: Path, path: Path, branch: str, *,
                   extra_branches: Iterable[str] = (), item: dict | None = None,
                   info_out: dict | None = None) -> str:
    """A local clone in the run directory on a new branch at the selected base commit (default remote
    branch, or an explicit/unambiguous active requirement branch), without any remote (`refs/remotes/*`
    stays empty so nothing can push and `_branch_ready` stays valid) and without hardlinks."""
    default_base = _remote_base(repo)
    candidates = [b for b in dict.fromkeys(extra_branches) if b != branch and is_safe_branch_name(b)]
    resolved = _fetch_extra_branches(repo, candidates) if candidates else {}
    target_branch = _select_target_branch(item, resolved)
    base = resolved[target_branch][1] if target_branch else default_base
    _clone_local_no_hardlinks(repo, path)
    _git(path, "remote", "remove", "origin")
    # Checkout the run branch BEFORE fetching active branches so HEAD never points to a branch being updated.
    made = _git(path, "checkout", "-q", "-b", branch, base, timeout=300)
    if made is None or made.returncode != 0:
        shutil.rmtree(path, ignore_errors=True)
        raise AutopilotError("git clone failed", "clone_failed")
    materialized: list[str] = []
    for b, (src_ref, _sha) in resolved.items():
        fetched = _git(path, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules",
                       str(repo), f"+{src_ref}:refs/heads/{b}", timeout=120)
        if fetched is not None and fetched.returncode == 0:
            materialized.append(b)
    if info_out is not None:
        info_out["branches"] = materialized
        info_out["base_branch"] = target_branch if target_branch in materialized else None
    return base


def _inside(sr: Path, path: str | None) -> bool:
    """Whether `path` is a run directory the tick made (the only kind it ever removes)."""
    if not path:
        return False
    root = (ap_dir(sr) / "worktrees").resolve()
    p = Path(path).resolve()
    return p != root and root in p.parents


def _inside_diagnose_dir(sr: Path, path: str | None) -> bool:
    """Whether `path` is a temporary diagnose directory strictly under `autopilot/diagnose`."""
    if not path:
        return False
    root = (ap_dir(sr) / "diagnose").resolve()
    try:
        p = Path(path).expanduser().resolve()
    except OSError:
        return False
    return p != root and root in p.parents


def _record_brought_back(ap: dict, repo: str | Path, head_sha: str,
                         *, clone_sha: str | None = None) -> None:
    """Record the exact branch SHA this run brought back into `repo`.
    When `clone_sha` is supplied, also record the clone SHA so repeated checks remain
    idempotent if `repo`'s branch is rebased onto a newer base while `clone` stays unchanged."""
    brought = ap.get("brought_back_shas")
    brought_map = dict(brought) if isinstance(brought, dict) else {}
    brought_map[str(repo)] = head_sha
    ap["brought_back_shas"] = brought_map
    if clone_sha is not None:
        brought_clone = ap.get("brought_back_clone_shas")
        clone_map = dict(brought_clone) if isinstance(brought_clone, dict) else {}
        clone_map[str(repo)] = clone_sha
        ap["brought_back_clone_shas"] = clone_map


def _bring_back(row: dict, ap: dict) -> str | None:
    """Fetch finished branches (with commits ahead of base) into their real repositories as local refs (no push).
    None on success; else a code. An existing ref with other commits is never overwritten."""
    entries = _repo_entries(row, ap)
    if not entries:
        return "head_unreadable"
    for entry in entries:
        repo, clone, branch, base = entry.get("repo"), entry.get("clone"), entry.get("branch"), entry.get("base")
        if not (repo and clone and branch):
            return "head_unreadable"
        if base is not None:
            ahead = _ahead_count(clone, base)
            if ahead is None:
                return "head_unreadable"
            if ahead < 1:
                continue
        head = _git(clone, "rev-parse", "HEAD")
        have = _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")
        if head is None or head.returncode != 0 or have is None:
            return "fetch_back_failed"
        head_sha = head.stdout.strip()
        rebase_update = False
        if have.returncode == 0:
            have_sha = have.stdout.strip()
            if have_sha == head_sha:
                _git(clone, "update-ref", "-d", EXISTING_BRANCH_REF)
                _record_brought_back(ap, repo, head_sha, clone_sha=head_sha)
                continue
            if _is_own_rebased_in_repo(
                repo, clone, have_sha, head_sha, base, ap,
                base_branch=entry.get("base_branch") or ap.get("base_branch"),
            ):
                _record_brought_back(ap, repo, have_sha, clone_sha=head_sha)
                continue
            if not _is_own_brought_ancestor(repo, clone, have_sha, head_sha, ap):
                if _is_own_brought_rebase(repo, have_sha, ap):
                    rebase_update = True
                else:
                    return "branch_exists"
        if rebase_update:
            run_id = _slug(str(row.get("run_id") or "run"))
            saved = _git(repo, "update-ref", f"{SAVED_PREFIX}rebase-{run_id}-{have_sha[:8]}", have_sha)
            if saved is None or saved.returncode != 0:
                return "fetch_back_failed"
            refspec = f"+refs/heads/{branch}:refs/heads/{branch}"
        else:
            refspec = f"{branch}:{branch}"
        got = _git(repo, "fetch", "--quiet", str(clone), refspec, timeout=300)
        if got is None or got.returncode != 0:
            return "fetch_back_failed"
        _git(clone, "update-ref", "-d", "refs/loome/rebase-base")
        _git(clone, "update-ref", "-d", EXISTING_BRANCH_REF)
        _record_brought_back(ap, repo, head_sha, clone_sha=head_sha)
    if ap.get("last_continue_reason") == "rebase_conflict":
        ap.pop("last_continue_reason", None)
    ap.pop("allow_rebase_update", None)
    return None


# -- saving a run folder's work before it is deleted (D-0795a2fe) -----------------------------
#
# A run folder is a clone without a remote and may hold the only copy of the work: commits never
# brought back, uncommitted changes, untracked files. Work from an agent run is untrusted, so the
# save reads the clone through git plumbing only, with every setting that could run its code forced off
# (hooks, fsmonitor, filters, replace refs, alternate-refs command), a throwaway index, explicit
# `--git-dir`/`--work-tree` and a scrubbed environment. Files are hashed raw (`--no-filters`), and
# symlinks are stored as links, never followed.

SAVE_AND_REMOVE, KEEP_FOLDER = "save and remove", "keep folder"
RESOLVE_AND_MERGE = "resolve and merge"
EXISTING_BRANCH_REF = "refs/loome/existing-branch"
STRANDED_RECOVERY_MAX_ATTEMPTS = 2
STRANDED_RECOVERY_COOLDOWN_S = 300
SAVED_PREFIX = "refs/loome/saved/"          # private: not refs/heads, so neither pushed nor a finished branch
SNAPSHOT_REF = "refs/loome-save/snapshot"   # temporary ref inside the clone, only to fetch from
MAX_SAVE_BYTES = 1 << 30                    # more uncommitted or new data than this is not copied
MAX_SCAN_BYTES = 1 << 20                    # a file larger than this is not scanned for private keys
_ZERO = "0" * 40
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_DATE = "2000-01-01T00:00:00+0000"          # fixed, so saving the same state twice gives the same commit
_NEUTRAL = run_outcome.NEUTRAL_GIT_CONFIG


class _SaveError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


def _save_env(**extra: str) -> dict[str, str]:
    return run_outcome.neutral_git_env(
        GIT_AUTHOR_NAME="loome autopilot",
        GIT_AUTHOR_EMAIL="autopilot@loome.invalid",
        GIT_COMMITTER_NAME="loome autopilot",
        GIT_COMMITTER_EMAIL="autopilot@loome.invalid",
        GIT_AUTHOR_DATE=_DATE,
        GIT_COMMITTER_DATE=_DATE,
        **extra,
    )


def _neutral() -> list[str]:
    return run_outcome.neutral_git_args()


def _check_no_symlinks_under(root: Path, label: str) -> None:
    if root.is_symlink() or not root.is_dir():
        raise _SaveError("clone_unreadable", f"{label} is not a plain directory")
    for here, dirs, files in os.walk(root):  # nothing inside git metadata may lead outside
        for name in (*dirs, *files):
            if os.path.islink(os.path.join(here, name)):
                raise _SaveError("clone_unreadable", f"a symlink inside {label}: {name}")


def _resolve_worktree_git(root: Path) -> tuple[Path, Path, Path]:
    """Return `(git_dir, common_git_dir, target_repo)` for a plain clone or linked git worktree."""
    gd = root / ".git"
    if gd.is_symlink():
        raise _SaveError("clone_unreadable", ".git is a symlink")
    if gd.is_dir():
        _check_no_symlinks_under(gd, ".git")
        return gd, gd, root
    if not gd.is_file():
        raise _SaveError("clone_unreadable", ".git is not a plain directory or worktree file")
    try:
        raw = gd.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise _SaveError("clone_unreadable", f".git unreadable: {type(exc).__name__}") from exc
    if not raw.startswith("gitdir:"):
        raise _SaveError("clone_unreadable", ".git file missing gitdir pointer")
    target_raw = raw[len("gitdir:"):].strip()
    if not target_raw:
        raise _SaveError("clone_unreadable", ".git file has empty gitdir")
    wt_gd = Path(target_raw) if os.path.isabs(target_raw) else Path(os.path.normpath(str(root / target_raw)))
    _check_no_symlinks_under(wt_gd, "gitdir")
    commondir_file = wt_gd / "commondir"
    if os.path.lexists(commondir_file):
        if commondir_file.is_symlink() or not commondir_file.is_file():
            raise _SaveError("clone_unreadable", "linked worktree commondir is invalid or a symlink")
        try:
            cd_raw = commondir_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise _SaveError("clone_unreadable", f"commondir unreadable: {type(exc).__name__}") from exc
        if not cd_raw:
            raise _SaveError("clone_unreadable", "empty commondir")
        cd = Path(cd_raw) if os.path.isabs(cd_raw) else Path(os.path.normpath(str(wt_gd / cd_raw)))
        _check_no_symlinks_under(cd, "commondir")
        target_repo = cd.parent if cd.name == ".git" else cd
        return wt_gd, cd, target_repo
    return wt_gd, wt_gd, root


class _Clone:
    """Git access to an untrusted clone (see the block comment above)."""

    def __init__(self, root: str | Path, index: Path, timeout: int = 900):
        self.root = Path(root)
        gd, common_gd, target_repo = _resolve_worktree_git(self.root)
        self.gd, self.common_gd, self.target_repo = gd, common_gd, target_repo
        self.index, self.timeout = index, timeout

    def git(self, *args: str, input: bytes | None = None, use_index: bool = False, ok: tuple[int, ...] = (0,),
            cwd: bool = False) -> bytes:
        extra = {"GIT_INDEX_FILE": str(self.index)} if use_index else {}
        argv = ["git", f"--git-dir={self.gd}", f"--work-tree={self.root}", *_neutral(), *args]
        try:
            p = subprocess.run(argv, input=input, capture_output=True, timeout=self.timeout, env=_save_env(**extra),
                               cwd=str(self.root) if cwd else None)
        except (OSError, subprocess.SubprocessError) as exc:
            raise _SaveError("git_failed", f"{args[0]}: {type(exc).__name__}") from exc
        if p.returncode not in ok:
            raise _SaveError("git_failed", f"{args[0]}: {p.stderr.decode(errors='replace').strip()[:200]}")
        return p.stdout if p.returncode == 0 else b""

    def head(self) -> str | None:
        """HEAD's commit; None for an unborn branch; anything unreadable raises."""
        got = self.git("rev-parse", "--verify", "-q", "HEAD^{commit}", ok=(0, 1)).decode().strip()
        if got:
            return got
        self.git("symbolic-ref", "-q", "HEAD")  # raises unless HEAD names a branch (so it is unborn)
        return None


def _names(raw: bytes) -> list[str]:
    return [n.decode("utf-8", "surrogateescape") for n in raw.split(b"\0") if n]


def _lstat(root: Path, rel: str) -> os.stat_result | None:
    """lstat of root/rel; None when it is missing or a parent is not a real directory (a symlink in the path)."""
    cur = root
    for part in rel.split("/")[:-1]:
        cur = cur / part
        try:
            if not stat.S_ISDIR(os.lstat(cur).st_mode):
                return None
        except OSError:
            return None
    try:
        return os.lstat(root / rel)
    except OSError:
        return None


def _snapshot(c: _Clone, write: bool) -> dict:
    """The clone's whole working state: HEAD plus changed, deleted and untracked (not ignored) files.
    Returns head, changes {path: (mode, sha) or None for a deletion}, ignored top-level names, the bytes
    of the changed files and, when `write`, the tree built on a throwaway index (objects are written
    into the clone's object store only then)."""
    head = c.head()
    before: dict[str, tuple[str, str]] = {}
    if head:
        for rec in _names(c.git("ls-tree", "-r", "-z", "--full-tree", head)):
            meta, path = rec.split("\t", 1)
            mode, _kind, sha = meta.split(" ")
            before[path] = (mode, sha)
    paths = set(before) | set(_names(c.git("ls-files", "-z", "--cached"))) | set(
        _names(c.git("ls-files", "-z", "--others", "--exclude-standard")))
    ignored = sorted({n for n in _names(c.git("ls-files", "-z", "--others", "--ignored", "--exclude-standard",
                                              "--directory")) if n != ".git"})
    w = ["-w"] if write else []
    regular: list[str] = []
    changes: dict[str, tuple[str, str] | None] = {}
    modes: dict[str, str] = {}
    sizes: dict[str, int] = {}
    for rel in sorted(paths):
        if rel.endswith("/"):  # `ls-files` shows an untracked nested repository as a bare directory
            raise _SaveError("nested_repository", rel)
        if before.get(rel, ("", ""))[0] == "160000":  # a submodule keeps its recorded commit; its inside is not saved
            if os.path.lexists(c.root / rel / ".git"):
                raise _SaveError("nested_repository", rel)
            continue
        st = _lstat(c.root, rel)
        if st is None or not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode) or stat.S_ISDIR(st.st_mode)):
            changes[rel] = None
        elif stat.S_ISDIR(st.st_mode):
            if os.path.lexists(c.root / rel / ".git"):
                raise _SaveError("nested_repository", rel)
            changes[rel] = None
        elif stat.S_ISLNK(st.st_mode):
            target = os.readlink(c.root / rel).encode("utf-8", "surrogateescape")
            changes[rel] = ("120000", c.git("hash-object", *w, "--no-filters", "--stdin", input=target).decode().strip())
        else:
            modes[rel] = "100755" if st.st_mode & 0o111 else "100644"
            regular.append(rel)
            sizes[rel] = st.st_size
    plain = [r for r in regular if not (r.startswith('"') or any(ch in r for ch in "\n\r"))]
    shas: dict[str, str] = {}
    if plain:
        got = c.git("hash-object", *w, "--no-filters", "--stdin-paths", cwd=True,
                    input="".join(r + "\n" for r in plain).encode("utf-8", "surrogateescape")).decode().split()
        if len(got) != len(plain):
            raise _SaveError("git_failed", "hash-object returned the wrong number of objects")
        shas = dict(zip(plain, got))
    for rel in regular:
        if rel not in shas:  # a name `--stdin-paths` cannot carry goes through its own process
            with open(c.root / rel, "rb") as fh:
                shas[rel] = c.git("hash-object", *w, "--no-filters", "--stdin", input=fh.read()).decode().strip()
        changes[rel] = (modes[rel], shas[rel])
    changes = {p: v for p, v in changes.items() if before.get(p) != v and not (v is None and p not in before)}
    out = {"head": head, "changes": changes, "ignored": ignored, "tree": None,
           "bytes": sum(sizes.get(p, 0) for p in changes)}
    if write:
        c.git("read-tree", *([head] if head else ["--empty"]), use_index=True)
        # deletions first, so a file replaced by a directory (or the reverse) never collides in the index
        recs = [f"0 {_ZERO}\t{p}\0" for p, v in changes.items() if v is None]
        recs += [f"{v[0]} {v[1]}\t{p}\0" for p, v in changes.items() if v]
        if recs:
            c.git("update-index", "-z", "--index-info", input="".join(recs).encode("utf-8", "surrogateescape"),
                  use_index=True)
        out["tree"] = c.git("write-tree", use_index=True).decode().strip()
    return out


def _secret_reason(c: _Clone, commit: str, excl: list[str], first: str | None, new: list[str]) -> str | None:
    """A code when what the save copies into the repository looks like a secret: a path loome already
    treats as a credential (the `stops` command gates) or a private-key block (`signals`). Looks at
    every object the repository lacks (`commit` and what it reaches, minus `excl`: `rev-list --objects`),
    so a key committed and deleted again in between is found too, and content the repository already
    has is not looked at. Paths come from the diffs of the `new` commits (so a duplicate blob cannot
    hide a name) and of the uncommitted part against HEAD (`first`); a merge commit is not diffed."""
    from core.workflow import stops
    import signals
    creds = dict(stops.COMMAND_GATES)["credentials"]
    objs = [line.split(" ", 1) for line in c.git("rev-list", "--objects", "--stdin",
                                                 input=_revs([commit], excl)).decode().splitlines()]
    diff = c.git("diff-tree", "-r", "-z", "--no-renames", "--name-only", "--diff-filter=ACMRT", first or EMPTY_TREE, commit)
    history = c.git("diff-tree", "--stdin", "--no-commit-id", "-r", "-z", "--root", "--no-renames", "--name-only",
                    "--diff-filter=ACMRT", input="".join(f"{n}\n" for n in new).encode()) if new else b""
    names = [o[1] for o in objs if len(o) > 1] + _names(diff) + _names(history)
    if any(creds.search(n) for n in names):
        return "secret_path"
    if objs:  # a blob above the scan size is skipped; the rest is read by one process
        shas = [o[0] for o in objs]
        info = [line.split() for line in c.git("cat-file", "--batch-check", input="".join(f"{s}\n" for s in shas).encode())
                .decode().splitlines()]
        blobs = [i[0] for i in info if len(i) == 3 and i[1] == "blob"]
        sizes = [int(i[2]) for i in info if len(i) == 3 and i[1] == "blob"]
        batches, cur, total = [], [], 0  # read in batches of at most 64 MiB, so memory stays bounded
        for sha, n in zip(blobs, sizes):
            if n <= MAX_SCAN_BYTES:
                if total + n > 64 << 20 and cur:
                    batches.append(cur)
                    cur, total = [], 0
                cur.append(sha)
                total += n
        batches.append(cur)
        for batch in batches:
            data = c.git("cat-file", "--batch", input="".join(f"{s}\n" for s in batch).encode()) if batch else b""
            pos = 0
            while pos < len(data):
                end = data.index(b"\n", pos)
                size = int(data[pos:end].split()[2])
                body = data[end + 1:end + 1 + size]
                pos = end + 1 + size + 1
                if signals._PEM_RE.search(body.decode("utf-8", "replace")):
                    return "secret_content"
    return None


def _real_git(repo: str, *args: str, input: str | None = None, ok: tuple[int, ...] = (0,)) -> str:
    try:
        p = subprocess.run(["git", "-C", repo, *_neutral(), *args], input=input, capture_output=True, text=True,
                           timeout=900, env=_save_env())
    except (OSError, subprocess.SubprocessError) as exc:
        raise _SaveError("git_failed", f"{args[0]}: {type(exc).__name__}") from exc
    if p.returncode not in ok:
        raise _SaveError("git_failed", f"{args[0]}: {p.stderr.strip()[:200]}")
    return p.stdout.strip() if p.returncode == 0 else ""


def _revs(include: list[str], exclude: list[str]) -> bytes:
    return "".join([f"{r}\n" for r in include] + [f"^{r}\n" for r in exclude]).encode()


def _unsaved(c: _Clone, repo: str, handled_head: bool) -> dict:
    """The commits the clone has and the repository lacks: {"tips", "new", "excl", "count"}. `new` are
    those commits (reachable from the clone's HEAD, local branches, tags and stashes, but from no ref
    of the repository), `tips` the clone refs among them, `excl` the commits the repository does hold
    (for `rev-list --not`), `count` the number of new commits. A commit counts as held when the
    repository has the object and reaches it from a ref, so a repository whose main moved on since the
    clone was made does not make the clone's old history look unsaved. With `handled_head` the branch
    was already brought back, so HEAD counts as held (a rebased and deleted branch must not look
    unsaved) while the other refs still count."""
    real = [f for f in (line.split() for line in _real_git(
        repo, "for-each-ref", "--format=%(objectname) %(objecttype)").splitlines()) if len(f) == 2]
    real_tips = [s for s, kind in real if kind in ("commit", "tag")]
    known = c.git("cat-file", "--batch-check", input="".join(f"{s}\n" for s in real_tips).encode()).decode()
    excl = [f[0] for f in (line.split() for line in known.splitlines()) if len(f) == 3]  # tips the clone holds
    head = c.head()
    if handled_head and head:
        excl.append(head)
    cands: dict[str, str] = {}
    if head and not handled_head:
        cands["HEAD"] = head
    refs = c.git("for-each-ref", "--format=%(objectname) %(objecttype) %(refname)").decode().splitlines()
    refs += [f"{s} commit refs/stash@{{{i}}}" for i, s in enumerate(  # older stashes are only in the stash's reflog
        c.git("reflog", "show", "--format=%H", "refs/stash", ok=(0, 128)).decode().split())]
    held_tips = set(real_tips)
    for line in refs:
        sha, kind, name = line.split(" ", 2)
        if sha in held_tips:
            continue  # the repository has this very tip as a ref of its own (the clone copied it); no namespace is exempt
        if kind not in ("commit", "tag"):
            raise _SaveError("unsupported_ref", f"{name} points at a {kind}")
        peeled = c.git("rev-parse", "--verify", "-q", f"{sha}^{{commit}}", ok=(0, 1)).decode().strip()
        if not peeled:
            raise _SaveError("unsupported_ref", f"{name} does not lead to a commit")
        cands[name] = peeled
    roots = sorted(set(cands.values()))
    listed = c.git("rev-list", "--stdin", input=_revs(roots, excl)).decode().split() if roots else []
    have = _real_git(repo, "cat-file", "--batch-check", input="".join(f"{s}\n" for s in listed)) if listed else ""
    present = [f[0] for f in (line.split() for line in have.splitlines()) if len(f) == 3 and f[1] == "commit"]
    unreachable = _real_git(repo, "rev-list", "--stdin", input="".join(
        [f"{s}\n" for s in present] + [f"^{s}\n" for s in real_tips])).split() if present else []
    new = sorted((set(listed) - set(present)) | set(unreachable))
    held = set(listed) - set(new)
    names: dict[str, list[str]] = {}
    for name, sha in sorted(cands.items()):
        names.setdefault(sha, []).append(name)
    return {"tips": [t for t in roots if t in set(new)], "new": new, "excl": excl + sorted(held), "count": len(new),
            "names": names}


def _save_clone_work(run_id: str, repo: str | None, clone: str | None, brought_back: bool = False,
                     ref_prefix: str = SAVED_PREFIX) -> dict:
    """Save one clone's commits and uncommitted state in its real repository under a private ref.

    The ref's commit has the clone's HEAD as its first parent, then the tips of any other local branch,
    tag or stash the repository lacks; its tree is the folder's working state. Returns
    {"state": "nothing"} when the clone is clean and holds no commit the repository lacks, else
    {"state": "saved", "ref", "commit", "files"} once the ref is verified. Raises `_SaveError` (and
    creates no ref) otherwise. Nothing is pushed; the clone's index and working tree are not touched.
    `brought_back`: the HEAD branch is already in the repository (a ready run), so only the uncommitted
    state and the other refs count."""
    if not (repo and clone and Path(clone).is_dir() and Path(repo).is_dir()):
        raise _SaveError("clone_unreadable", "no repository or folder recorded")
    _real_git(repo, "rev-parse", "--git-dir")
    scratch = Path(tempfile.mkdtemp(prefix="loome-save-"))
    try:
        c = _Clone(clone, scratch / "index")
        snap = _snapshot(c, write=False)
        head = snap["head"]
        lost = _unsaved(c, repo, brought_back)
        if not snap["changes"] and not lost["tips"]:
            return {"state": "nothing"}
        if snap["bytes"] > MAX_SAVE_BYTES:
            raise _SaveError("too_large", f"{snap['bytes']} bytes of new or changed files")
        snap = _snapshot(c, write=True)
        parents = [p for p in ([head] if head else []) + [t for t in lost["tips"] if t != head]]
        msg = f"loome autopilot: saved work of run {run_id}\n\nparents:\n" + "".join(
            f"{p} {', '.join(lost['names'].get(p, ['HEAD'] if p == head else []))}\n" for p in parents)
        commit = c.git("commit-tree", snap["tree"], *[a for p in parents for a in ("-p", p)], "-m", msg).decode().strip()
        why = _secret_reason(c, commit, lost["excl"], head, lost["new"])
        if why:
            raise _SaveError(why, "the saved copy would contain a credential-looking file")
        base_ref = ref_prefix + _slug(str(run_id))
        common_repo = _real_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        same_common = bool(common_repo and Path(common_repo).resolve() == c.common_gd.resolve())
        for n in range(1, 10):  # an existing ref with other work is never overwritten: the next free name is used
            ref = base_ref if n == 1 else f"{base_ref}-{n}"
            have = _real_git(repo, "rev-parse", "--verify", "-q", ref, ok=(0, 1))
            if not have:
                if same_common:
                    _real_git(repo, "update-ref", ref, commit)
                else:
                    c.git("update-ref", SNAPSHOT_REF, commit)
                    _real_git(repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
                              str(c.gd), f"{SNAPSHOT_REF}:{ref}")
                    c.git("update-ref", "-d", SNAPSHOT_REF, ok=(0, 1))
                break
            if have == commit or (not lost["tips"] and
                                  _real_git(repo, "rev-parse", "--verify", f"{ref}^{{tree}}") == snap["tree"]):
                commit = have  # this very state was saved before (a crash between saving and recording)
                break
        else:
            raise _SaveError("saved_ref_differs", f"{base_ref} and its numbered names already hold other work")
        if _real_git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}") != commit or \
                _real_git(repo, "rev-parse", "--verify", f"{ref}^{{tree}}") != snap["tree"]:
            raise _SaveError("verify_failed", "the saved ref does not point to the expected commit")
        _real_git(repo, "rev-list", "--objects", "--quiet", ref, "--not", "--branches", "--tags", "--remotes")
        return {"state": "saved", "ref": ref, "commit": commit, "files": len(snap["changes"])}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _save_work(row: dict, ap: dict, brought_back: bool | set[str] = False) -> dict:
    """Save the run folder's commits and uncommitted state into each real repository under a private ref."""
    entries = _repo_entries(row, ap)
    if not isinstance(ap.get("repos"), list):
        repo = entries[0]["repo"] if entries else ap.get("repo")
        clone = entries[0]["clone"] if entries else row.get("worktree")
        is_brought = brought_back if isinstance(brought_back, bool) else (clone in brought_back)
        return _save_clone_work(row["run_id"], repo, clone, is_brought)
    if not entries:
        return {"state": "nothing"}
    saved_list: list[dict] = []
    for entry in entries:
        clone = entry.get("clone")
        is_brought = brought_back if isinstance(brought_back, bool) else (clone in brought_back)
        res = _save_clone_work(row["run_id"], entry.get("repo"), clone, is_brought)
        if res["state"] == "saved":
            saved_list.append({**res, "name": entry.get("name"), "repo": entry.get("repo")})
    if not saved_list:
        return {"state": "nothing"}
    return {
        "state": "saved",
        "ref": saved_list[0]["ref"],
        "commit": saved_list[0]["commit"],
        "files": sum(s["files"] for s in saved_list),
        "repos": saved_list,
    }


_PROJECTED_WS_ENTRIES = frozenset({
    run_outcome.RESULT_FILE, ".mcp.json", ".agents", ".codex", ".claude", ".metadata_never_index",
})


def _multi_repo_stray_count(row: dict, entries: list[dict]) -> int | None:
    """Count unexpected files/dirs directly inside a multi-repo workspace root; None if unreadable."""
    wt = row.get("worktree")
    if not wt:
        return None
    wt_path = Path(wt)
    if not wt_path.is_dir():
        return None
    try:
        wt_res = wt_path.resolve()
        if any(e.get("clone") and Path(e["clone"]).resolve() == wt_res for e in entries):
            return 0
        allowed = set(_PROJECTED_WS_ENTRIES)
        for e in entries:
            clone = e.get("clone")
            if clone and Path(clone).parent.resolve() == wt_res:
                allowed.add(Path(clone).name)
        return sum(1 for p in wt_res.iterdir() if p.name not in allowed)
    except OSError:
        return None


def _work_report(row: dict, ap: dict) -> dict | None:
    """What a folder holds that is not in the repository yet, for the H6 question; None if unreadable."""
    entries = _repo_entries(row, ap)
    if not entries:
        return None
    total_commits = 0
    total_files = 0
    ignored: list[str] = []
    scratch = None
    try:
        scratch = Path(tempfile.mkdtemp(prefix="loome-save-"))
        for idx, entry in enumerate(entries):
            clone, repo = entry.get("clone"), entry.get("repo")
            if not clone or not Path(clone).is_dir() or not repo or not Path(repo).is_dir():
                return None
            c = _Clone(clone, scratch / f"index-{idx}", timeout=120)  # the tick holds its lock meanwhile
            snap = _snapshot(c, write=False)
            total_commits += _unsaved(c, repo, False)["count"]
            total_files += len(snap["changes"])
            for name in snap["ignored"]:
                if name != run_outcome.RESULT_FILE and name not in ignored:
                    ignored.append(name)
        stray = _multi_repo_stray_count(row, entries)
        if stray is None:
            return None
        total_files += stray
        return {"commits": total_commits, "files": total_files, "ignored": ignored[:5]}
    except Exception:  # noqa: BLE001 - a question is still opened; its body says the folder was not read
        return None
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)


def _ingest_outcome_screenshots(sr: Path, row: dict, ap: dict, out: dict) -> list[dict]:
    """Ingest post-fix verification screenshots declared in `.loome-result.json` strictly from `worktree`.

    Checks the cached `ap["verification_screenshots"]` BEFORE returning `[]` when the worktree has
    already been removed (e.g. `_remove_clone` runs before `on_completed` calls this again).
    """
    outcome = ap.get("outcome") if isinstance(ap.get("outcome"), dict) else {}
    raw_shots = outcome.get("screenshots")
    if not isinstance(raw_shots, list) or not raw_shots:
        return []
    norm_raw_shots = [str(s) for s in raw_shots[:10]]
    item_info = ap.get("item") if isinstance(ap.get("item"), dict) else {}
    item_ref = str(item_info.get("alias") or item_info.get("id") or row.get("work_item_ref") or "").strip()
    if not item_ref:
        return []
    wt_raw = row.get("worktree")
    if not isinstance(wt_raw, str) or not wt_raw.strip():
        return []
    wt_path = Path(wt_raw)
    if wt_path.is_symlink():
        return []
    prev_key = ap.get("verification_screenshots_key")
    if not wt_path.exists():
        # Worktree was already removed (e.g. by `_remove_clone`): return preserved ingested screenshots.
        if (
            ap.get("verification_screenshots_ingested")
            and isinstance(prev_key, list)
            and len(prev_key) == 2
            and prev_key[1] == norm_raw_shots
        ):
            return list(ap.get("verification_screenshots") or [])
        return []
    if not wt_path.is_dir():
        return []
    try:
        wt_root = wt_path.resolve(strict=True)
    except OSError:
        return []
    shots_key = [str(wt_root), norm_raw_shots]
    if prev_key == shots_key:
        return list(ap.get("verification_screenshots") or [])
    # Never re-ingest a file whose SHA-256 matches an existing non-verification (input) attachment.
    input_shas: set[str] = set()
    for att in item_info.get("attachments") or []:
        if isinstance(att, dict) and str(att.get("role") or "input").strip().lower() != "verification":
            sha = att.get("sha256")
            if isinstance(sha, str) and sha.strip():
                input_shas.add(sha.strip().lower())
    ingested: list[dict] = []
    for rel in raw_shots[:10]:
        cleaned = media_mod.normalize_relative_screenshot_path(rel)
        if cleaned is None:
            continue
        parts = cleaned.split("/")
        cand = wt_root.joinpath(*parts)
        resolved_src: Path | None = None
        try:
            if not cand.is_symlink() and cand.is_file():
                res = cand.resolve(strict=True)
                if res.is_relative_to(wt_root) and all(
                    not wt_root.joinpath(*parts[:i + 1]).is_symlink() for i in range(len(parts))
                ):
                    resolved_src = res
        except OSError:
            resolved_src = None
        if resolved_src is None:
            continue
        read_res = media_mod._read_verified_image_bytes(resolved_src, media_mod.MAX_CALLBACK_MEDIA_BYTES)
        if read_res is None:
            continue
        raw_bytes, _mime = read_res
        if hashlib.sha256(raw_bytes).hexdigest().lower() in input_shas:
            continue
        try:
            recs = media_mod.ingest_local_attachments(
                sr, item_ref, [resolved_src], origin="post_fix", role="verification",
                alt="Verification screenshot",
            )
            ingested.extend(recs)
        except media_mod.MediaError as exc:
            out.setdefault("warnings", []).append(
                f"{row.get('run_id')}: verification screenshot skipped ({exc})"
            )
    ap["verification_screenshots_key"] = shots_key
    ap["verification_screenshots_ingested"] = True
    ap["verification_screenshots"] = ingested
    if ingested:
        _log(sr, "verification_screenshots_ingested", run_id=row.get("run_id"),
             item=item_ref, count=len(ingested))
    return ingested


def _remove_clone(sr: Path, row: dict, ap: dict, out: dict, persist: Callable[[], None],
                  episode: str | None = None, brought_back: bool | set[str] = False) -> bool:
    """Save the run folder's work, then delete the folder. True when it is gone. A failed save keeps
    the folder and records the reason on the run; the tick does not try it again. `persist` writes `ap`
    to the run row; it runs once the save is recorded and before anything is deleted, so a crash
    in between never loses where the work went. A folder that is already gone has nothing to save.
    `episode` names the question this answers; a record made for another one is never trusted."""
    _ingest_outcome_screenshots(sr, row, ap, out)
    save = ap.get("save") or {}
    if save.get("episode") != episode:
        save = {}
    if not Path(row["worktree"]).exists() and save.get("state") != "saved":
        ap["save"] = save = {"state": "nothing", "episode": episode, "at": _iso(_utcnow())}
    if save.get("state") not in ("saved", "nothing"):
        try:
            save = {**_save_work(row, ap, brought_back), "episode": episode, "at": _iso(_utcnow())}
        except Exception as exc:  # noqa: BLE001 - whatever went wrong, the folder stays
            code = exc.code if isinstance(exc, _SaveError) else "save_failed"
            detail = exc.detail if isinstance(exc, _SaveError) else type(exc).__name__
            ap["save"] = {"state": "kept", "reason": code, "detail": detail[:200], "episode": episode,
                          "at": _iso(_utcnow())}
            _log(sr, "save_failed", run_id=row["run_id"], code=code, detail=detail[:200])
            out["warnings"].append(f"{row['run_id']}: the run folder was kept, its work could not be saved ({code})")
            return False
        ap["save"] = save
        if save["state"] == "saved":
            _log(sr, "saved", run_id=row["run_id"], ref=save["ref"], commit=save["commit"], files=save["files"])
        persist()
    shutil.rmtree(row["worktree"], ignore_errors=True)
    if Path(row["worktree"]).exists():  # the work is saved, but the folder would not go: tried again next tick
        ap["save"] = {**save, "reason": "remove_failed"}
        return False
    _unbind_run_clones(sr, row, ap)
    return True


def _unbind_run_clones(sr: Path, row: dict, ap: dict | None = None) -> None:
    """Best-effort symmetric unbind of a removed run's clone paths from `worktree_bindings.json`."""
    targets: list[str] = []
    wt = row.get("worktree")
    if isinstance(wt, str) and wt.strip():
        targets.append(wt)
    ap_clone = (ap or {}).get("clone")
    if isinstance(ap_clone, str) and ap_clone.strip():
        targets.append(ap_clone)
    ap_repos = (ap or {}).get("repos")
    if isinstance(ap_repos, list):
        for entry in ap_repos:
            if isinstance(entry, dict) and isinstance(entry.get("clone"), str) and entry["clone"].strip():
                targets.append(entry["clone"])
    seen: set[str] = set()
    for target in targets:
        if target in seen:
            continue
        seen.add(target)
        try:
            worktree_bind.unbind_worktree(sr, target)
        except Exception:  # noqa: BLE001 - best-effort unbind never blocks clone cleanup
            pass


class _Ctx:
    """Everything the launch phase shares."""

    def __init__(self, sr, store, cfg, items, ctx, launcher, intake_start, resolve_repo, intake_ready,
                 sched_cfg, now, out, intake_repro_pending=None, intake_only=None, project_root=None,
                 intake_prep_pending=None, repo_branches=None, available_repos=None, intake_repro=None,
                 decision_db=None, repo_bootstrap=None):
        self.sr, self.store, self.cfg, self.items, self.hitl_ctx = sr, store, cfg, items, ctx
        self.launcher, self.intake_start, self.resolve_repo = launcher, intake_start, resolve_repo
        self.intake_ready, self.sched_cfg, self.now, self.out = intake_ready, sched_cfg, now, out
        self.intake_repro_pending = intake_repro_pending
        self.intake_repro = intake_repro
        self.intake_only = intake_only
        self.project_root = project_root
        self.intake_prep_pending = intake_prep_pending
        self.repo_branches = repo_branches
        self.available_repos = available_repos
        self.decision_db = decision_db
        self.repo_bootstrap = repo_bootstrap
        self.reserved = dict.fromkeys(autopilot_config.DEFAULTS["slots"], 0)
        self.readings: dict | None = None  # this tick's admission readings (auto slot sizing)
        self.quota_cap: int | None = None  # quota cap for background slots (auto slot sizing)
        self.ready_items_once: list[dict] | None = None  # reused once from `_record_slot_sizing`
        self.observed_background_startable: int | None = None  # counted once by `_new_background`
        self.observed_ready_items: list[dict] | None = None  # reused by `_check_starvation`
        self.max_background_slots: int | None = None  # stepped concurrency cap from admission
        self.weight_budget_bg_cap: int | None = None  # unified weight budget cap for BG runs
        self._prep_pending_cache: list[dict] | None = None
        self._prep_pending_loaded: bool = False
        self.repo_skip_checked: set[str] = set()
        self._skip_counts: dict | None = None
        self._skip_counts_loaded: bool = False

    def get_skip_counts(self) -> dict | None:
        """Load `skip-counts.json` once per tick and cache it on this `_Ctx`."""
        if not self._skip_counts_loaded:
            self._skip_counts = _load_skip_counts(self.sr)
            self._skip_counts_loaded = True
        return self._skip_counts

    def get_prep_pending(self) -> list[dict] | None:
        """Fetch `intake_prep_pending()` once per tick and cache it on this `_Ctx`."""
        if self.intake_prep_pending is None:
            return None
        if not self._prep_pending_loaded:
            self._prep_pending_cache = self.intake_prep_pending()
            self._prep_pending_loaded = True
        return self._prep_pending_cache

    def limit(self, kind: str) -> int:
        base = slot_sizing.limit(kind, state_root=self.sr, config=self.cfg, readings=self.readings,
                                 quota_cap=self.quota_cap)
        if kind == "background":
            if self.max_background_slots is not None and self.max_background_slots >= 0:
                base = min(base, self.max_background_slots)
            if self.weight_budget_bg_cap is not None and self.weight_budget_bg_cap >= 0:
                base = min(base, self.weight_budget_bg_cap)
        return base - self.reserved[kind]

    def get_project_root(self) -> Path | None:
        raw = self.project_root() if callable(self.project_root) else self.project_root
        if not raw:
            return None
        try:
            p = Path(raw).expanduser().resolve()
        except OSError:
            return None
        return p if p.is_dir() else None


def _unique_slug(name: str, used: set[str]) -> str:
    base = _slug(name)
    cand = base
    n = 2
    while cand in used:
        cand = f"{base}-{n}"
        n += 1
    used.add(cand)
    return cand


def ensure_worktrees_dir(sr: Path) -> Path:
    """Create `autopilot/worktrees/` and mark it `.metadata_never_index` (best-effort)."""
    wt_root = (ap_dir(sr) / "worktrees").resolve()
    wt_root.mkdir(parents=True, exist_ok=True)
    marker = wt_root / ".metadata_never_index"
    try:
        if not marker.is_symlink():
            fd = os.open(
                str(marker),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o644,
            )
            os.close(fd)
    except (FileExistsError, OSError):
        pass
    return wt_root


def _read_projected_mcp(work_dir: Path, projected_names: Iterable[str],
                        skipped_tracked: Iterable[str] = ()) -> dict[str, Any] | None:
    """Read ONLY loome-projected `.mcp.json` entries for `projected_names` in `work_dir`."""
    if ".mcp.json" in set(skipped_tracked):
        return None
    names = set(projected_names)
    if not names:
        return None
    mcp_path = work_dir / ".mcp.json"
    if mcp_path.is_symlink() or not mcp_path.is_file():
        return None
    try:
        data = json.loads(mcp_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    raw_servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(raw_servers, dict):
        return None
    projected = {k: v for k, v in raw_servers.items() if k in names and isinstance(v, dict)}
    return {"mcpServers": projected} if projected else None


def _project_workspace_connectors(c: _Ctx, prep: dict) -> None:
    """Project layered connectors + clone permissions into an ephemeral autopilot workspace.

    Fail-closed when the configured environment profile cannot be loaded, and non-fatal when no
    connectors are configured. Never touches global host trust files or `restored-clones.json`,
    and stores projected `mcp_config` on `prep` only when `project_clone` succeeded cleanly.
    """
    install_dir = str(LOOME_ROOT / "install")
    if install_dir not in sys.path:
        sys.path.append(install_dir)
    try:
        from loome_install import common, extensions, mcp_config, permissions, projectcfg, restore

        source = LOOME_ROOT
        user = common.user_scope()
        landed = user.root / common.USER_NAME
        env_file = user.root / common.LOCAL_NAME / extensions.ENVIRONMENT_FILE
        prof: dict[str, Any] = {}
        if env_file.is_file():
            try:
                env_data = json.loads(env_file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                c.out["warnings"].append(f"connector profile load failed: {env_file}: {exc}")
                return
            if not isinstance(env_data, dict):
                c.out["warnings"].append(f"connector profile load failed: {env_file} must be a JSON object")
                return
            env_name = env_data.get("env")
            if env_name:
                if not isinstance(env_name, str) or not (source / restore.ENV_DIR / f"{env_name}.json").is_file():
                    c.out["warnings"].append(f"connector profile load failed: unknown environment {env_name!r}")
                    return
                try:
                    prof = restore.environment(source, env_name, landed if landed.is_dir() else None)
                except common.LoomeError as exc:
                    c.out["warnings"].append(f"connector profile load failed: {exc}")
                    return

        by_name: dict[str, Any] = {}
        if landed.is_dir() and (landed / "connectors.json").is_file():
            person_servers = mcp_config.load_file(landed / "connectors.json", "person layer connectors.json")
            off = {
                n for n, e in extensions.collect(landed, user.root).items()
                if e["kind"] == "connector" and not e["enabled"]
            }
            person_servers = {n: d for n, d in person_servers.items() if n not in off}
            by_name = restore._filter(person_servers, prof, "person")
        elif (user.root / common.CONFIG_NAME / "connectors.json").is_file():
            by_name = restore._filter(mcp_config.load(user), prof, "person")

        def _load_repo_connectors(repo_path: Path) -> tuple[dict[str, Any], dict[str, Any], bool]:
            found = projectcfg.project_config(repo_path, user.root)
            if found is None:
                proj_root = c.get_project_root()
                if proj_root is not None and proj_root.resolve() != repo_path.resolve():
                    found = projectcfg.project_config(proj_root, user.root)
            cfg_root = found.project_root if found else repo_path
            cfg_dir = found.config_dir if found else (repo_path / common.LOOME_DIRNAME / common.CONFIG_NAME)
            borrowed = cfg_root.resolve() != repo_path.resolve()
            project_servers = mcp_config.load_file(
                cfg_dir / "connectors.json", f"{cfg_root.name}/connectors.json",
            )
            policy = permissions.config_policy(
                common.Scope("repo", cfg_root, cfg_root / common.LOOME_DIRNAME), cfg_dir,
            )
            servers = {n: by_name.get(n, d) for n, d in project_servers.items()}
            servers = restore._filter(servers, prof, "project")
            own = {n: d for n, d in servers.items() if n not in by_name}
            filtered_policy, _skipped = restore.clone_policy(policy, own)
            return servers, filtered_policy, borrowed

        def _has_policy_rules(pol: dict[str, Any]) -> bool:
            return any(pol[s][d] for s in permissions.SECTIONS for d in permissions.DECISIONS)

        def _project_one(target_dir: Path, servers: dict[str, Any], policy: dict[str, Any] | None,
                         *, exclude_git: bool) -> tuple[list[str], list[str]]:
            skipped_tracked: list[str] = []
            conflicts, names, rules = restore.project_clone(
                source, user, target_dir, servers, policy,
                skip_tracked=True, skipped_out=skipped_tracked,
            )
            if conflicts:
                for msg in conflicts:
                    c.out["warnings"].append(f"connector projection skipped: {msg}")
                return [], skipped_tracked
            if skipped_tracked:
                c.out["warnings"].append(
                    f"connector projection skipped file(s) tracked by git in {target_dir}: "
                    f"{', '.join(skipped_tracked)}"
                )
            if exclude_git and (names or rules):
                skipped_set = set(skipped_tracked)
                tracked_proc = common.safe_git(target_dir, "ls-files", "-z", check=False)
                if tracked_proc.returncode == 0:
                    skipped_set.update(p for p in tracked_proc.stdout.split("\0") if p)
                host_files = [
                    f for f in restore.clone_host_files(source, user, target_dir)
                    if f not in skipped_set
                ]
                _exclude_git_paths(target_dir, host_files)
            return names, skipped_tracked

        entries = prep.get("entries") or []
        projected_names: list[str] = []
        cwd_skipped_tracked: list[str] = []
        if prep.get("plain"):
            proj_root = c.get_project_root()
            if proj_root is not None:
                servers, _pol, _borrowed = _load_repo_connectors(proj_root)
                if servers:
                    projected_names, cwd_skipped_tracked = _project_one(
                        prep["cwd"], servers, None, exclude_git=False)
        elif len(entries) == 1 and Path(entries[0]["clone"]).resolve() == Path(prep["cwd"]).resolve():
            entry = entries[0]
            servers, policy, borrowed = _load_repo_connectors(Path(entry["repo"]))
            effective_policy = None if borrowed else policy
            if servers or (effective_policy is not None and _has_policy_rules(effective_policy)):
                projected_names, cwd_skipped_tracked = _project_one(
                    Path(entry["clone"]), servers, effective_policy, exclude_git=True)
        else:
            merged_servers: dict[str, Any] = {}
            for entry in entries:
                servers, policy, borrowed = _load_repo_connectors(Path(entry["repo"]))
                merged_servers.update(servers)
                effective_policy = None if borrowed else policy
                if servers or (effective_policy is not None and _has_policy_rules(effective_policy)):
                    _project_one(Path(entry["clone"]), servers, effective_policy, exclude_git=True)
            if not merged_servers:
                proj_root = c.get_project_root()
                if proj_root is not None:
                    merged_servers, _pol, _borrowed = _load_repo_connectors(proj_root)
            if merged_servers:
                projected_names, cwd_skipped_tracked = _project_one(
                    prep["cwd"], merged_servers, None, exclude_git=False)

        tracked_in_cwd: set[str] = set()
        if (prep["cwd"] / ".git").exists():
            tracked_proc = common.safe_git(prep["cwd"], "ls-files", "-z", check=False)
            if tracked_proc.returncode == 0:
                tracked_in_cwd = {p for p in tracked_proc.stdout.split("\0") if p}
        if projected_names and ".mcp.json" not in cwd_skipped_tracked and ".mcp.json" not in tracked_in_cwd:
            mcp_cfg = _read_projected_mcp(prep["cwd"], projected_names, cwd_skipped_tracked)
            if mcp_cfg:
                prep["mcp_config"] = mcp_cfg
    except Exception as exc:  # noqa: BLE001 - connector projection never breaks a run
        _log(c.sr, "connector_projection_failed", error=f"{type(exc).__name__}: {exc}")
        c.out["warnings"].append(f"connector projection failed: {type(exc).__name__}: {exc}")


def _is_multi_container(prep: dict) -> bool:
    """True when `prep['cwd']` is a parent container holding cloned repo subdirectories."""
    entries = prep.get("entries") or []
    if len(entries) >= 2:
        return True
    if len(entries) == 1:
        return Path(entries[0]["clone"]).resolve() != Path(prep["cwd"]).resolve()
    return False


def _repo_extra_branches(c: _Ctx, repo_name: str, item: dict | None) -> list[str]:
    branches = list(c.repo_branches(repo_name, item) or []) if c.repo_branches else []
    for b in _extract_item_branches(item, branches):
        if b not in branches:
            branches.append(b)
    for b in (item or {}).get("requirement_branches") or []:
        if b not in branches:
            branches.append(b)
    return branches


def _plain_workspace(c: _Ctx, row: dict, sa: dict, suffix: str, *,
                     project_connectors: bool,
                     skipped_repos: list[tuple[str, str]] | None = None) -> dict:
    """Create a plain non-git workspace directory."""
    ap = _ap(sa)
    wt_root = ensure_worktrees_dir(c.sr)
    path = wt_root / f"ws-{suffix}-{row['run_id'][-6:]}"
    path.mkdir(parents=True, exist_ok=True)
    dir_id = _directory_id(path)
    if not dir_id:
        shutil.rmtree(path, ignore_errors=True)
        raise AutopilotError("cannot identify the new run directory", "head_unreadable")
    sa["directory_id"] = dir_id
    sa["plain_directory"] = True
    ap["repos"] = []
    prep: dict[str, Any] = {
        "cwd": path,
        "branch": None,
        "entries": [],
        "plain": True,
        "skipped_repos": list(skipped_repos or []),
    }
    if project_connectors:
        _project_workspace_connectors(c, prep)
    return prep


def _prepare_workspace(c: _Ctx, row: dict, sa: dict, raw_repos: list[str], key: str, *, repro: bool,
                       item: dict | None = None, allow_project_root: bool = True,
                       project_connectors: bool = True,
                       resolved_pairs: list[tuple[str, Path]] | None = None,
                       isolate_clone_errors: bool = False) -> dict:
    """Prepare an isolated workspace: 1-repo clone, multi-repo parent dir of clones, or 0-repo workspace."""
    ap = _ap(sa)
    wt_root = ensure_worktrees_dir(c.sr)
    suffix = f"repro-{key}" if repro else key
    branch = f"autopilot/{suffix}"

    if resolved_pairs is None:
        if any(not store_model.parse_repo_ref(r)[0] for r in raw_repos):
            raise AutopilotError("repo not resolvable", "no_repo")
        repos = list(dict.fromkeys(store_model.parse_repo_ref(r)[0] for r in raw_repos))
        if not repos:
            root = c.get_project_root() if allow_project_root else None
            if root is not None and (root / ".git").exists():
                resolved_pairs = [(root.name or "workspace", root)]
            else:
                resolved_pairs = []
        else:
            seen_paths: set[Path] = set()
            resolved_pairs = []
            for name in repos:
                p = c.resolve_repo(name) if c.resolve_repo else None
                if p is None:
                    raise AutopilotError("repo not resolvable", "no_repo")
                rp = p.resolve()
                if rp not in seen_paths:
                    seen_paths.add(rp)
                    resolved_pairs.append((name, p))

    if not resolved_pairs:
        return _plain_workspace(c, row, sa, suffix, project_connectors=project_connectors)

    if len(resolved_pairs) == 1:
        name, real_repo = resolved_pairs[0]
        path = wt_root / f"{_slug(name)}-{suffix}-{row['run_id'][-6:]}"
        binfo: dict[str, Any] = {}
        try:
            ap["base"] = _clone_checked(
                c, real_repo, path, branch,
                extra_branches=_repo_extra_branches(c, name, item), item=item, info_out=binfo,
            )
        except AutopilotError as exc:
            if not isolate_clone_errors:
                raise
            shutil.rmtree(path, ignore_errors=True)
            c.out["warnings"].append(f"{row['run_id']}: context repo {name} skipped ({exc.code})")
            if exc.code == "fetch_failed":
                raise
            return _plain_workspace(
                c, row, sa, suffix,
                project_connectors=project_connectors,
                skipped_repos=[(name, exc.code)],
            )
        dir_id = _directory_id(path)
        if not dir_id:
            shutil.rmtree(path, ignore_errors=True)
            raise AutopilotError("cannot identify the new run directory", "head_unreadable")
        sa["directory_id"] = dir_id
        ap["repo"], ap["clone"] = str(real_repo), str(path)
        entry = {"name": name, "repo": str(real_repo), "clone": str(path), "base": ap["base"], "branch": branch}
        if binfo.get("branches"):
            entry["branches"] = binfo["branches"]
        if binfo.get("base_branch"):
            entry["base_branch"] = binfo["base_branch"]
            ap["base_branch"] = binfo["base_branch"]
        prep: dict[str, Any] = {
            "cwd": path, "branch": branch, "entries": [entry], "plain": False, "skipped_repos": [],
        }
        if project_connectors:
            _project_workspace_connectors(c, prep)
        if c.repo_bootstrap is not None and not ap.get("prep"):
            _apply_bootstrap(c, row, name, real_repo, path)
        return prep

    cwd = wt_root / f"multi-{suffix}-{row['run_id'][-6:]}"
    cwd.mkdir(parents=True, exist_ok=True)
    entries: list[dict] = []
    skipped_repos: list[tuple[str, str]] = []
    used_slugs: set[str] = set()
    try:
        for name, real_repo in resolved_pairs:
            clone_dir = cwd / _unique_slug(name, used_slugs)
            binfo = {}
            try:
                base = _clone_checked(
                    c, real_repo, clone_dir, branch,
                    extra_branches=_repo_extra_branches(c, name, item), item=item, info_out=binfo,
                )
            except AutopilotError as exc:
                if not isolate_clone_errors:
                    raise
                shutil.rmtree(clone_dir, ignore_errors=True)
                skipped_repos.append((name, exc.code))
                c.out["warnings"].append(f"{row['run_id']}: context repo {name} skipped ({exc.code})")
                continue
            if not repro:
                _ignore_result(clone_dir)
            if c.repo_bootstrap is not None and not ap.get("prep"):
                _apply_bootstrap(c, row, name, real_repo, clone_dir)
            entry = {
                "name": name,
                "repo": str(real_repo),
                "clone": str(clone_dir),
                "base": base,
                "branch": branch,
            }
            if binfo.get("branches"):
                entry["branches"] = binfo["branches"]
            if binfo.get("base_branch"):
                entry["base_branch"] = binfo["base_branch"]
            entries.append(entry)
        if not entries:
            shutil.rmtree(cwd, ignore_errors=True)
            if any(code == "fetch_failed" for _name, code in skipped_repos):
                raise AutopilotError("git fetch failed for all context repositories", "fetch_failed")
            return _plain_workspace(
                c, row, sa, suffix,
                project_connectors=project_connectors,
                skipped_repos=skipped_repos,
            )
        dir_id = _directory_id(cwd)
        if not dir_id:
            raise AutopilotError("cannot identify the new run directory", "head_unreadable")
    except Exception:
        shutil.rmtree(cwd, ignore_errors=True)
        raise
    sa["directory_id"] = dir_id
    ap["repos"] = entries
    prep = {"cwd": cwd, "branch": branch, "entries": entries, "plain": False, "skipped_repos": skipped_repos}
    if project_connectors:
        _project_workspace_connectors(c, prep)
    return prep


def _apply_bootstrap(c: _Ctx, row: dict, repo_name: str, real_repo: Path, clone_dir: Path) -> None:
    """Apply configured per-repo `worktree_bootstrap` steps (best-effort)."""
    if c.repo_bootstrap is None:
        return
    try:
        bcfg = c.repo_bootstrap(repo_name)
    except Exception as exc:  # noqa: BLE001
        c.out["warnings"].append(f"{row['run_id']}: worktree_bootstrap lookup failed for {repo_name}: {exc}")
        return
    if not isinstance(bcfg, dict) or not bcfg:
        return
    try:
        bres = worktree_bootstrap.apply_repo_bootstrap(real_repo, clone_dir, bcfg)
    except Exception as exc:  # noqa: BLE001
        c.out["warnings"].append(f"{row['run_id']}: worktree_bootstrap failed for {repo_name}: {exc}")
        return
    for w in bres.get("warnings") or []:
        c.out["warnings"].append(f"{row['run_id']}: {repo_name}: {w}")


def _branch_prompt_block(entries: list[dict]) -> str:
    lines: list[str] = []
    for e in entries:
        branches = e.get("branches") or []
        base_b = e.get("base_branch")
        if not branches and not base_b:
            continue
        desc = f"- {e['name']}: local feature branches {', '.join(branches)}"
        if base_b:
            desc += f" (current branch is based on {base_b})"
        lines.append(desc)
    if not lines:
        return ""
    return "Local feature branches materialized in this workspace:\n" + "\n".join(lines) + "\n"


def _multi_repo_prompt_block(entries: list[dict], result_file: str) -> str:
    lines = [f"- {e['name']}: {e['clone']} (branch: {e['branch']})" for e in entries]
    return (
        "Repositories cloned in this workspace (commit changes locally inside each affected "
        f"repository directory; write {result_file} in this workspace root):\n"
        + "\n".join(lines) + "\n"
    )


def _merge_read_only_dirs(sa: dict, extra_dirs: list[str]) -> None:
    if not extra_dirs:
        return
    merged: list[str] = []
    for d in (*(sa.get("read_only_dirs") or ()), *extra_dirs):
        if isinstance(d, str) and d.strip() and d not in merged:
            merged.append(d)
    if merged:
        sa["read_only_dirs"] = merged


def _research_read_only_dir(sr: Path) -> list[str]:
    """Return `[resolved_research_dir]` when `<state-root>/research` is a real directory."""
    if sr.is_symlink():
        return []
    research_dir = sr / "research"
    if not research_dir.is_symlink() and research_dir.is_dir():
        try:
            resolved_research = research_dir.resolve()
            if resolved_research.parent == sr.resolve():
                return [str(resolved_research)]
        except OSError:
            return []
    return []


def _materialize_item_media(c: _Ctx, item: dict) -> tuple[str, list[str]]:
    """Materialize item attachments into `<state-root>/attachments/` and return `(prompt_block, read_only_dirs)`."""
    links = [str(u).strip() for u in (item.get("links") or ()) if isinstance(u, str) and str(u).strip()]
    links_block = f"Links: {', '.join(links)}\n" if links else ""
    item_ref = str(item.get("alias") or item.get("id") or "item")
    media_warnings: list[str] = []
    try:
        attachments, media_warnings = media_mod.materialize_for_item(c.sr, item_ref, item)
    except Exception as exc:  # noqa: BLE001 - best-effort materialization never blocks a run
        attachments = media_mod.strip_uncontained_paths(c.sr, item_ref, item.get("attachments") or [])
        media_warnings = [f"media materialization failed ({type(exc).__name__}: {exc})"]
    attachments = media_mod.strip_uncontained_paths(c.sr, item_ref, attachments)
    for w in media_warnings:
        c.out["warnings"].append(f"{item_ref}: {w}")
    media_block = media_mod.format_media_prompt(attachments, media_warnings)
    extra_dirs: list[str] = []
    has_local = any(
        isinstance(a, dict) and (
            media_mod.is_contained_attachment_path(c.sr, item_ref, a.get("local_path"))
            or media_mod.is_contained_attachment_path(c.sr, item_ref, a.get("preview_path"))
        )
        for a in attachments
    )
    if has_local:
        try:
            att_dir = media_mod.attachments_dir_for(c.sr, item_ref).resolve()
            if not media_mod.attachments_dir_for(c.sr, item_ref).is_symlink() and att_dir.is_dir():
                extra_dirs.append(str(att_dir))
        except (media_mod.MediaError, OSError, ValueError):
            pass
    return f"{links_block}{media_block}", extra_dirs


def _prepare_item_row(c: _Ctx, row: dict, sa: dict) -> None:
    """Re-check the item, clone and branch (or workspace), `work-item start` (the T2 exception), prompt file.

    Raises AutopilotError before anything external stays behind (the caller deletes the row); the
    clone is removed again when `work-item start` fails.
    """
    ap = _ap(sa)
    item = ap["item"]
    already_linked = bool(ap.get("already_linked"))
    if not already_linked:
        if c.intake_ready is None or item["id"] not in {i["id"] for i in c.intake_ready()}:
            raise AutopilotError("the item is no longer ready and auto-start", "item_not_ready")
    key = _slug(str(item.get("alias") or item["id"]))
    prep = _prepare_workspace(c, row, sa, item.get("repos") or [], key, repro=False, item=item)
    path, branch, entries = prep["cwd"], prep["branch"], prep["entries"]
    if not already_linked:
        if c.intake_start is None:
            shutil.rmtree(path, ignore_errors=True)
            raise AutopilotError("no work-item start hook", "intake_start_failed")
        _log(c.sr, "t2_exception", what="work-item start", item=item["id"], run_id=row["run_id"],
             note="transitions and pushes the shared work_item record")
        try:
            c.intake_start(item["id"], key)
        except Exception as exc:
            shutil.rmtree(path, ignore_errors=True)
            raise AutopilotError(f"work-item start failed: {type(exc).__name__}", "intake_start_failed") from exc
        c.out["t2_exceptions"].append({"what": "work-item start", "item": item["id"]})
    c.store.set_fields(row["run_id"], worktree=str(path), branch=branch)
    if not prep["plain"]:
        for entry in entries:
            try:
                worktree_bind.bind_worktree(
                    c.sr,
                    entry["clone"],
                    work_item_ref=item.get("alias") or item["id"],
                    parent_repo=entry.get("repo") or None,
                    run_id=row["run_id"],
                    title=item.get("title"),
                    source="loome",
                    bind_stops=False,
                    now=c.now,
                )
            except Exception:  # noqa: BLE001 - best-effort binding/adapter sync never blocks item prep
                pass
        if not _is_multi_container(prep):
            _ignore_result(path)
    summary = f"Summary: {item['summary']}\n" if item.get("summary") else ""
    summary += f"{item['answers']}\n" if item.get("answers") else ""
    media_text, extra_dirs = _materialize_item_media(c, item)
    if media_text:
        summary += media_text
    extra_dirs = [*extra_dirs, *_research_read_only_dir(c.sr)]
    _merge_read_only_dirs(sa, extra_dirs)
    if prep["plain"]:
        summary += (f"Workspace note: this directory is not a git repository; "
                    f"write {run_outcome.RESULT_FILE} in this directory.\n")
    elif _is_multi_container(prep):
        summary += _multi_repo_prompt_block(entries, run_outcome.RESULT_FILE)
    summary += _branch_prompt_block(entries)
    item_type = _item_type(item)
    sa["cwd"] = str(path)
    sa["prompt_file"] = _prompt_file(c.sr, row["run_id"], BACKGROUND_PROMPT.format(
        ref=item.get("alias") or item["id"], type=item_type or "work", title=item.get("title") or "",
        summary=summary))
    sa["write_access"] = True
    sa["dev_run"] = True  # every later start or resume builds the same development request
    sa["sandbox"] = bool((c.cfg or {}).get("sandbox", False))  # D-02a97955: default False
    if prep.get("mcp_config") and not sa["sandbox"]:
        sa["mcp_config"] = prep["mcp_config"]
    else:
        sa.pop("mcp_config", None)
    sa.setdefault("timeout", DEV_TIMEOUT)
    if item_type in ((c.sched_cfg or {}).get("kind_task_type") or {}):
        sa["kind"] = item_type
    else:
        sa.setdefault("task_type", "implement")


def _get_available_repos(c: _Ctx) -> list[dict]:
    """Return normalized registered business repositories from `c.available_repos`, or `[]`."""
    raw = c.available_repos() if callable(c.available_repos) else None
    if not isinstance(raw, list):
        return []
    seen: set[str] = set()
    out: list[dict] = []
    for entry in raw:
        if isinstance(entry, str):
            name = entry.strip()
            meta = {"name": name, "rel": None, "url": None, "available": True}
        elif isinstance(entry, dict) and isinstance(entry.get("name"), str):
            name = entry["name"].strip()
            meta = {
                "name": name,
                "rel": entry.get("rel"),
                "url": entry.get("url"),
                "available": bool(entry.get("available", True)),
            }
        else:
            continue
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(meta)
    return out


def _match_item_repos(
    item: dict | None,
    available: list[dict],
    resolve_repo: Callable[[str], Path | None] | None,
    *,
    project_root: Path | None = None,
) -> list[str]:
    """Structurally match exact registered repo names verbatim in title/summary/ref/links."""
    if not isinstance(item, dict) or not available or resolve_repo is None:
        return []
    parts = [str(item.get(k) or "") for k in ("title", "summary", "ref") if item.get(k)]
    links = item.get("links")
    if isinstance(links, list):
        parts.extend(str(x) for x in links if isinstance(x, str) and x.strip())
    text = "\n".join(parts)
    if not text:
        return []
    root_resolved = project_root.resolve() if project_root is not None else None
    matched: list[str] = []
    for entry in available:
        if not entry.get("available", True):
            continue
        name = entry["name"]
        if not re.search(rf"(?<![A-Za-z0-9._-]){re.escape(name)}(?![A-Za-z0-9._-])", text, re.IGNORECASE):
            continue
        p = resolve_repo(name)
        if p is None:
            continue
        if root_resolved is not None and p.resolve() == root_resolved:
            continue
        if name not in matched:
            matched.append(name)
    return matched


def _resolve_context_repos(c: _Ctx, item: dict, *, max_repos: int) -> tuple[list[str], list[str], list[dict]]:
    """Select business repos to auto-mount for a 0-repo prep/repro run.

    Returns `(matched, selected, available)` where `matched` are verbatim registry-name hits
    and `selected` falls back to locally resolvable registered business repos (capped at `max_repos`).
    """
    try:
        available = _get_available_repos(c)
    except Exception as exc:  # noqa: BLE001 - registry lookup never blocks prep/repro
        c.out["warnings"].append(f"available_repos lookup failed: {type(exc).__name__}: {exc}")
        return [], [], []
    if not available or max_repos <= 0:
        return [], [], available
    root = c.get_project_root()
    matched = _match_item_repos(item, available, c.resolve_repo, project_root=root)
    if matched:
        return matched, matched[:max_repos], available
    root_resolved = root.resolve() if root is not None else None
    resolvable: list[str] = []
    for entry in available:
        if not entry.get("available", True):
            continue
        name = entry["name"]
        p = c.resolve_repo(name) if c.resolve_repo else None
        if p is None:
            continue
        if root_resolved is not None and p.resolve() == root_resolved:
            continue
        resolvable.append(name)
        if len(resolvable) >= max_repos:
            break
    return [], resolvable, available


def _prepare_context_workspace(
    c: _Ctx,
    row: dict,
    sa: dict,
    context_repos: list[str],
    key: str,
    *,
    repro: bool,
    item: dict | None = None,
    include_project_root: bool = True,
    project_connectors: bool = True,
) -> dict:
    """Prepare a workspace containing `project_root` (if git) plus auto-mounted business repos.

    Clone failures on individual optional context repos are isolated as warnings so one offline
    repository does not block collecting context from the remaining repositories.
    """
    target_pairs: list[tuple[str, Path]] = []
    seen_paths: set[Path] = set()
    root = c.get_project_root() if include_project_root else None
    root_resolved = root.resolve() if root is not None and (root / ".git").exists() else None
    if root_resolved is not None:
        seen_paths.add(root_resolved)
        target_pairs.append((root.name or "workspace", root))
    business_names: set[str] = set()
    for name in dict.fromkeys(context_repos):
        p = c.resolve_repo(name) if c.resolve_repo else None
        if p is None:
            continue
        rp = p.resolve()
        if rp in seen_paths:
            continue
        seen_paths.add(rp)
        business_names.add(name)
        target_pairs.append((name, p))

    prep = _prepare_workspace(
        c, row, sa, [], key, repro=repro, item=item,
        allow_project_root=False, project_connectors=project_connectors,
        resolved_pairs=target_pairs, isolate_clone_errors=True,
    )
    if context_repos:
        mounted_business = [
            e for e in (prep.get("entries") or [])
            if root_resolved is None or Path(e["repo"]).resolve() != root_resolved
        ]
        skipped = prep.get("skipped_repos") or []
        if not mounted_business and any(
            code == "fetch_failed" and name in business_names for name, code in skipped
        ):
            if prep.get("cwd"):
                shutil.rmtree(prep["cwd"], ignore_errors=True)
            raise AutopilotError("git fetch failed for all context repositories", "fetch_failed")
    return prep


def _context_repos_prompt_block(
    entries: list[dict],
    matched: list[str],
    skipped_repos: list[tuple[str, str]],
    available: list[dict],
    *,
    project_root: Path | None = None,
) -> str:
    """Summarize auto-mounted business repositories and unmounted registry entries."""
    root_resolved = project_root.resolve() if project_root is not None else None
    biz_entries = [
        e for e in entries
        if root_resolved is None or Path(e["repo"]).resolve() != root_resolved
    ]
    mounted_names = {e["name"] for e in biz_entries}
    reason_label = "matched by name in item" if matched else "auto-mounted from project registry (item repos was empty)"
    lines = [f"Business repositories {reason_label}:"]
    for e in biz_entries:
        lines.append(f"- {e['name']}: {e['clone']}")
    root_names = {project_root.name or "workspace"} if project_root is not None else set()
    filtered_skipped = [(name, code) for name, code in skipped_repos if name not in root_names]
    skipped_names = {n for n, _code in filtered_skipped}
    for name, code in filtered_skipped:
        lines.append(f"- {name}: not mounted ({code})")
    other_unmounted = [
        a["name"] for a in available
        if a["name"] not in mounted_names and a["name"] not in skipped_names
    ]
    if other_unmounted:
        lines.append(f"- Not mounted (unavailable or over context cap): {', '.join(other_unmounted)}")
    return "\n".join(lines) + "\n"


def _prepare_repro_row(c: _Ctx, row: dict, sa: dict) -> None:
    """Clone and branch (or workspace) for a repro run, and its prompt. No `work-item start`: the item is still `intake`."""
    ap = _ap(sa)
    item = ap["repro"]
    key = _slug(str(item.get("alias") or item["id"]))
    raw_repos = [r for r in (item.get("repos") or []) if isinstance(r, str) and r.strip()]
    auto_matched: list[str] = []
    auto_context: list[str] = []
    available_repos: list[dict] = []
    skipped_repos: list[tuple[str, str]] = []
    if not raw_repos:
        max_ctx = max(0, int((c.cfg or {}).get("prep_max_context_repos", PREP_MAX_CONTEXT_REPOS)))
        if max_ctx > 0:
            auto_matched, auto_context, available_repos = _resolve_context_repos(c, item, max_repos=max_ctx)
    if auto_context:
        prep = _prepare_context_workspace(
            c, row, sa, auto_context, key, repro=True, item=item,
            include_project_root=True, project_connectors=True,
        )
        skipped_repos = prep.get("skipped_repos") or []
    else:
        prep = _prepare_workspace(c, row, sa, raw_repos, key, repro=True, item=item)
    path, branch, entries = prep["cwd"], prep["branch"], prep["entries"]
    if auto_context:
        root = c.get_project_root()
        root_resolved = root.resolve() if root is not None else None
        ap["context_repos"] = [
            e["name"] for e in entries
            if root_resolved is None or Path(e["repo"]).resolve() != root_resolved
        ]
    c.store.set_fields(row["run_id"], worktree=str(path), branch=branch)
    summary = f"Summary: {item['summary']}\n" if item.get("summary") else ""
    media_text, extra_dirs = _materialize_item_media(c, item)
    if media_text:
        summary += media_text
    extra_dirs = [*extra_dirs, *_research_read_only_dir(c.sr)]
    _merge_read_only_dirs(sa, extra_dirs)
    guidance = _pop_repro_guidance(c.sr, item["id"])
    if guidance:
        summary += f"Replan guidance: {guidance}\n"
    if prep["plain"]:
        summary += f"Workspace note: this directory is not a git repository; write {REPRO_RESULT} in this directory.\n"
    elif _is_multi_container(prep):
        summary += _multi_repo_prompt_block(entries, REPRO_RESULT)
    if auto_context:
        summary += _context_repos_prompt_block(
            entries, auto_matched, skipped_repos, available_repos,
            project_root=c.get_project_root(),
        )
    summary += _branch_prompt_block(entries)
    sa["cwd"] = str(path)
    sa["prompt_file"] = _prompt_file(c.sr, row["run_id"], REPRO_PROMPT.format(
        ref=item.get("alias") or item["id"], title=item.get("title") or "", summary=summary, result=REPRO_RESULT))
    if len(entries) == 1:
        head = _git(entries[0]["clone"], "rev-parse", "HEAD")
        ap["commit"] = head.stdout.strip() if head is not None and head.returncode == 0 else None
    elif len(entries) >= 2:
        commits = {}
        for entry in entries:
            head = _git(entry["clone"], "rev-parse", "HEAD")
            if head is not None and head.returncode == 0 and head.stdout.strip():
                commits[entry["name"]] = head.stdout.strip()
        ap["commits"] = commits
        ap["commit"] = ", ".join(f"{n}:{s[:12]}" for n, s in commits.items()) if commits else None
    else:
        ap["commit"] = None
    sa["write_access"] = True
    sa["dev_run"] = True
    sa["sandbox"] = bool((c.cfg or {}).get("sandbox", False))
    if prep.get("mcp_config") and not sa["sandbox"]:
        sa["mcp_config"] = prep["mcp_config"]
    else:
        sa.pop("mcp_config", None)
    sa.setdefault("timeout", DEV_TIMEOUT)
    sa["task_type"] = "repro"


def _prepare_prep_row(c: _Ctx, row: dict, sa: dict) -> None:
    """Lightweight read-only workspace (clones for resolvable/context repos, else plain dir) and prompt for `prep`."""
    ap = _ap(sa)
    item = ap["prep"]
    key = _slug(str(item.get("alias") or item["id"]))
    raw_repos = [r for r in (item.get("repos") or []) if isinstance(r, str) and r.strip()]
    resolvable = [r for r in raw_repos if c.resolve_repo and c.resolve_repo(r) is not None]
    unresolvable = [r for r in raw_repos if r not in resolvable]
    auto_matched: list[str] = []
    auto_context: list[str] = []
    available_repos: list[dict] = []
    skipped_repos: list[tuple[str, str]] = []
    if not raw_repos:
        max_ctx = max(0, int((c.cfg or {}).get("prep_max_context_repos", PREP_MAX_CONTEXT_REPOS)))
        if max_ctx > 0:
            auto_matched, auto_context, available_repos = _resolve_context_repos(c, item, max_repos=max_ctx)
    if auto_context:
        prep = _prepare_context_workspace(
            c, row, sa, auto_context, f"prep-{key}", repro=False, item=item,
            include_project_root=True, project_connectors=False,
        )
        skipped_repos = prep.get("skipped_repos") or []
    else:
        try:
            prep = _prepare_workspace(
                c, row, sa, resolvable, f"prep-{key}", repro=False, item=item,
                allow_project_root=(not raw_repos), project_connectors=False,
            )
        except AutopilotError as exc:
            if resolvable:
                raise
            if exc.code != "no_remote_branch":
                c.out["warnings"].append(f"{row['run_id']}: project workspace clone skipped ({exc.code}); using plain dir")
            prep = _prepare_workspace(
                c, row, sa, [], f"prep-{key}", repro=False, item=item,
                allow_project_root=False, project_connectors=False,
            )
    path, branch, entries = prep["cwd"], prep["branch"], prep["entries"]
    if auto_context:
        root = c.get_project_root()
        root_resolved = root.resolve() if root is not None else None
        ap["context_repos"] = [
            e["name"] for e in entries
            if root_resolved is None or Path(e["repo"]).resolve() != root_resolved
        ]
    c.store.set_fields(row["run_id"], worktree=str(path), branch=branch)
    commits: dict[str, str] = {}
    for entry in entries:
        head = _git(entry["clone"], "rev-parse", "HEAD")
        if head is not None and head.returncode == 0 and head.stdout.strip():
            commits[entry["name"]] = head.stdout.strip()[:12]
    ap["commits"] = commits
    summary = f"Summary: {item['summary']}\n" if item.get("summary") else ""
    media_text, extra_dirs = _materialize_item_media(c, item)
    if media_text:
        summary += media_text
    extra_dirs = [*extra_dirs, *_research_read_only_dir(c.sr)]
    _merge_read_only_dirs(sa, extra_dirs)
    if unresolvable:
        summary += f"Unresolvable repos on this host (not cloned): {', '.join(unresolvable)}\n"
    if _is_multi_container(prep):
        summary += "Cloned repositories in this workspace:\n" + "\n".join(
            f"- {e['name']}: {e['clone']}" for e in entries
        ) + "\n"
    if auto_context:
        summary += _context_repos_prompt_block(
            entries, auto_matched, skipped_repos, available_repos,
            project_root=c.get_project_root(),
        )
    summary += _branch_prompt_block(entries)
    ctx_data = item.get("context")
    ctx_lines: list[str] = []
    if isinstance(ctx_data, dict):
        open_wi = ctx_data.get("open_work_items") or ctx_data.get("open_intake") or []
        parents = ctx_data.get("recent_work_items") or ctx_data.get("recent_iterations") or []
        if open_wi:
            ctx_lines.append("Open and active work items (for duplicate/attach/link checks):")
            for r in open_wi[:50]:
                ref = r.get("number") or r.get("alias") or r.get("id")
                links = r.get("links") or []
                links_desc = f" links={', '.join(links[:3])}" if links else ""
                ctx_lines.append(f"- {ref} [{r.get('status')}/{_item_type(r) or '?'}]: {r.get('title')}{links_desc}")
        if parents:
            ctx_lines.append("Active/recent parent work items:")
            for it in parents[:20]:
                leg = f" legacy={','.join(it['legacy'])}" if it.get("legacy") else ""
                ctx_lines.append(f"- {it.get('ref')} [{it.get('status')}]{leg}: {it.get('title')}")
    # Method 1: host-side read-only fact pre-injection (never fails prep, zero shell in prep agent).
    graph_dec_refs = [r for r in (item.get("graph_decision_refs") or []) if isinstance(r, str) and r.strip()]
    existing_stale = [dict(x) for x in (item.get("stale_decision") or []) if isinstance(x, dict)]
    if c.decision_db is not None and item.get("id") and (not graph_dec_refs or not existing_stale):
        try:
            wi_rec = c.decision_db.get(item["id"])
            if isinstance(wi_rec, dict) and wi_rec.get("kind") == "work_item":
                if not existing_stale:
                    wi_sd = (wi_rec.get("data") or {}).get("stale_decision")
                    if isinstance(wi_sd, list):
                        existing_stale = [dict(x) for x in wi_sd if isinstance(x, dict)]
                if not graph_dec_refs:
                    graph_dec_refs.extend(stale_guardrails.extract_graph_decision_refs(wi_rec))
        except Exception:  # noqa: BLE001 - host pre-injection never fails prep
            pass
    ref_tokens = stale_guardrails.extract_item_ref_tokens(item)
    commit_matches = stale_guardrails.match_target_branch_commits(entries, ref_tokens)
    dec_refs = stale_guardrails.extract_decision_refs(item, include_graph_links=graph_dec_refs or None)
    dec_statuses = (
        stale_guardrails.lookup_decision_statuses(c.decision_db, dec_refs)
        if c.decision_db is not None and dec_refs else []
    )
    host_context = stale_guardrails.format_prep_host_context(
        commit_matches, dec_statuses, stale_decisions=existing_stale or None,
    )
    context_block = ("\n".join(ctx_lines) + "\n") if ctx_lines else ""
    if host_context:
        context_block = (context_block + "\n" if context_block else "") + host_context
    sa["cwd"] = str(path)
    sa["prompt_file"] = _prompt_file(c.sr, row["run_id"], PREP_PROMPT.format(
        ref=item.get("label") or item.get("alias") or item["id"],
        type=_item_type(item) or "feature",
        status=item.get("status") or "intake",
        prep_kind=item.get("prep_kind") or "feature",
        title=item.get("title") or "",
        summary=summary,
        context=context_block,
        basis=item.get("basis") or "",
        repos_json=json.dumps(raw_repos, ensure_ascii=False),
    ))
    sa["task_type"] = "research"
    sa["write_access"] = False
    sa["tools"] = []
    sa["sandbox"] = False
    sa.setdefault("timeout", PREP_TIMEOUT)


def _start_args_for(row: dict, sa: dict, nonce: str) -> list[str]:
    argv = ["run", "start", "--run-id", row["run_id"], "--nonce", nonce, "--cwd", sa["cwd"],
            "--prompt-file", sa["prompt_file"]]
    if sa.get("kind"):
        argv += ["--kind", sa["kind"]]
    else:
        argv += ["--task-type", str(sa.get("task_type") or "implement")]
    if sa.get("pinned_pool") and sa.get("pool"):
        argv += ["--pool", sa["pool"]]
    if sa.get("impl_host"):
        argv += ["--impl-host", sa["impl_host"]]
    if row.get("work_item_ref"):
        argv += ["--work-item", row["work_item_ref"]]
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


def _has_quota_for_task_type(c: _Ctx, task_type: str) -> bool:
    """Read-only quota pool eligibility check for `task_type` (never mutates `c.out["skipped"]`)."""
    if not c.sched_cfg:
        return True
    import quota_runs
    try:
        if not quota_runs._balancing_on(c.sched_cfg):
            return True
        pick = quota_runs.quota_pick(c.sr, c.sched_cfg, task_type, now=c.now)
    except Exception:  # noqa: BLE001 - unexpected quota probe/config error fails open
        return True
    if pick.get("pool") is None and (pick.get("rejected") or []):
        return False
    return True


def _precheck_quota_eligible(c: _Ctx, sa: dict, ap: dict) -> bool:
    """Check quota pool eligibility before cloning a new workspace when balancing is enabled."""
    if not c.sched_cfg or sa.get("cwd") or (sa.get("pinned_pool") and sa.get("pool")):
        return True
    item_meta = ap.get("item")
    repro_meta = ap.get("repro")
    prep_meta = ap.get("prep")
    if isinstance(item_meta, dict):
        meta = item_meta
        ktt = c.sched_cfg.get("kind_task_type") or {}
        item_kind = _item_type(meta)
        sa_kind = sa.get("type") or sa.get("kind")
        if item_kind in ktt:
            task_type = ktt[item_kind]
        elif sa_kind in ktt:
            task_type = ktt[sa_kind]
        else:
            task_type = sa.get("task_type") or "implement"
    elif isinstance(repro_meta, dict):
        meta = repro_meta
        task_type = "repro"
    elif isinstance(prep_meta, dict):
        meta = prep_meta
        task_type = "research"
    else:
        return True
    import quota_runs
    try:
        if not quota_runs._balancing_on(c.sched_cfg):
            return True
        pick = quota_runs.quota_pick(c.sr, c.sched_cfg, task_type, now=c.now, impl_host=sa.get("impl_host"))
    except Exception:  # noqa: BLE001 - unexpected quota probe/config error fails open
        return True
    if pick.get("pool") is None:
        if not (pick.get("rejected") or []):
            return True
        c.out["skipped"].append({"item": meta.get("id"), "reason": "no_eligible_pool"})
        return False
    return True


def _launch_row(c: _Ctx, row: dict) -> str:
    """Claim a queued row under its slot and start or resume it detached.

    Returns "started", "no_slot" (the row stays queued), "no_quota" (pre-clone quota check found
    no eligible pool), "dep_blocked", "deps_pending", "skipped", "dropped" (a new item row that
    could not be started: its row is deleted, nothing external is left behind) or "manual".
    """
    sa = _sa(row)
    if isinstance(sa.get("orchestration"), dict):
        c.out["skipped"].append({"run_id": row["run_id"], "reason": "orchestration_managed"})
        return "skipped"
    dep_st = c.store.dep_status(row["run_id"])
    if not dep_st["satisfied"]:
        if dep_st["blocked"]:
            if row.get("error_code") != "dep_blocked":
                c.store.set_fields(row["run_id"], error_code="dep_blocked", error_detail="dep_blocked")
            c.out["skipped"].append({
                "run_id": row["run_id"],
                "reason": "dep_blocked",
                "failed_deps": dep_st["failed"],
            })
            return "dep_blocked"
        if row.get("error_code") == "dep_blocked":
            c.store.set_fields(row["run_id"], error_code=None, error_detail=None)
        c.out["skipped"].append({
            "run_id": row["run_id"],
            "reason": "deps_pending",
            "pending_deps": dep_st["pending"],
        })
        return "deps_pending"
    if row.get("error_code") == "dep_blocked":
        c.store.set_fields(row["run_id"], error_code=None, error_detail=None)
    ap = _ap(sa)
    resume = ap.get("resume")
    restart = resume and resume.get("reason") == "restart"
    if resume:  # re-check before every resume: the worktree HEAD must still be on the branch
        code = _head_code(row)
        if restart and not code:
            try:
                if not Path(sa["cwd"]).samefile(row["worktree"]):
                    code = "head_moved"
            except (KeyError, TypeError, OSError, ValueError):
                code = "head_unreadable"
        if code:
            _escalate(c.store, c.items, row, code, c.out, from_status="queued")
            return "manual"
        if restart:
            if sa.get("prompt_file") and "orig_prompt_file" not in ap:
                ap["orig_prompt_file"] = sa["prompt_file"]
            sa["prompt_file"] = resume["prompt_file"]
            ap["restart_messages"] = resume.get("messages", [])
            if not resume.get("auto_continue"):
                ap["restart_attempt"] = True  # the launch gives the crash attempt back if its pool fails
    elif not sa.get("cwd") and not ap.get("item") and not ap.get("repro") and not ap.get("prep"):
        _fail_row(c, row, "no_start_args")
        return "manual"
    if not resume and not _precheck_quota_eligible(c, sa, ap):
        return "no_quota"
    if sa.get("write_access") and row.get("kind") in ("background", "scheduled"):
        sa.setdefault("dev_run", True)  # a never-started resume must build the same development request
        sa.setdefault("sandbox", bool((c.cfg or {}).get("sandbox", False)))
    nonce = uuid.uuid4().hex
    ap["nonce"] = nonce
    ap["phase"] = "prepare"
    ap.pop("resume", None)
    ap.pop("delivering", None)
    if resume and resume.get("messages"):
        ap["delivering"] = resume["messages"]
    ap.pop("processed", None)
    ap.pop("launcher", None)
    ap.pop("outcome", None)
    ap.pop("verification_screenshots_ingested", None)
    ap.pop("verification_screenshots_key", None)
    ap.pop("verification_screenshots", None)
    ap.pop("auto_continue_stopped", None)
    sa.pop("last_result", None)
    kind = _slot_kind(row)
    if not slots.acquire(c.store, row["run_id"], kind, c.limit(kind), start_args=sa, pid=None,
                         pid_started_at=None, boot_time=None, error_code=None, error_detail=None):
        return "no_slot"
    try:
        if resume and not restart:
            if ap.get("item"):
                _ignore_own_result(c.sr, row)
            resume_reason = resume.get("reason")
            include_reason = bool(resume_reason and (not resume.get("messages") or resume_reason == "follow_up"))
            pid = c.launcher(["run", "resume", "--run-id", row["run_id"], "--nonce", nonce,
                              "--prompt-file", resume["prompt_file"],
                              *(["--reason", resume_reason] if include_reason else [])], row["run_id"])
            _record_launcher(c, row["run_id"], nonce, pid)
            c.out["started"].append({"run_id": row["run_id"], "mode": "resume", "reason": resume.get("reason")})
        else:
            if "item" in ap and not sa.get("cwd"):
                _prepare_item_row(c, row, sa)
                c.store.set_fields(row["run_id"], start_args=sa)
            elif "repro" in ap and not sa.get("cwd"):
                _prepare_repro_row(c, row, sa)
                c.store.set_fields(row["run_id"], start_args=sa)
            elif "prep" in ap and not sa.get("cwd"):
                _prepare_prep_row(c, row, sa)
                c.store.set_fields(row["run_id"], start_args=sa)
            pid = c.launcher(_start_args_for(c.store.get_run(row["run_id"]), sa, nonce), row["run_id"])
            _record_launcher(c, row["run_id"], nonce, pid)
            if "item" in ap:
                _prepared_ok(c, ap)
            c.out["started"].append({"run_id": row["run_id"], "mode": "start"})
    except AutopilotError as exc:
        if exc.code == "fetch_failed" and ("repro" in ap or "prep" in ap):  # nothing happened: give the attempt back
            c.store.delete_run(row["run_id"], ("running",))
            key_kind = "repro" if "repro" in ap else "prep"
            c.out["skipped"].append({"item": ap[key_kind]["id"], "reason": "fetch_failed"})
            return "fetch_failed"
        if "item" in ap and exc.code in ("item_not_ready", "no_repo", "no_remote_branch", "clone_failed",
                                         "intake_start_failed", "fetch_failed"):
            if ap.get("already_linked"):
                _fail_row(c, row, exc.code)
                return "manual"
            c.store.delete_run(row["run_id"], ("running",))
            c.out["skipped"].append({"item": ap["item"]["id"], "reason": exc.code})
            _prepare_failed(c, row, ap["item"]["id"], exc.code)
            return "dropped"
        _fail_row(c, row, exc.code)
        return "manual"
    except Exception as exc:  # noqa: BLE001 - never leave a claimed row `running` without a process
        _log(c.sr, "launch_failed", run_id=row["run_id"], error=f"{type(exc).__name__}: {exc}")
        _fail_row(c, row, "spawn_failed")
        return "manual"
    return "started"


def _record_launcher(c: _Ctx, run_id: str, nonce: str, pid: Any) -> None:
    """The launcher process the tick just started: its pid keeps a not-yet-adopted run alive."""
    if isinstance(pid, int) and pid > 0:
        c.store.merge_autopilot(run_id, nonce, launcher={"pid": pid, "started_at": liveness.process_started_at(pid)})


# -- items that keep failing to prepare ---------------------------------------------------------


def _failures_path(sr: Path) -> Path:
    return ap_dir(sr) / "item-failures.json"


def _load_failures(sr: Path) -> dict:
    try:
        data = json.loads(_failures_path(sr).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_failures(sr: Path, data: dict) -> None:
    _write_private(_failures_path(sr), json.dumps(data))


def _prepared_ok(c: _Ctx, ap: dict) -> None:
    data = _load_failures(c.sr)
    if data.pop(ap["item"]["id"], None) is not None:
        _save_failures(c.sr, data)


def _prepare_failed(c: _Ctx, row: dict, item_id: str, code: str) -> None:
    """Count a clone or prepare failure; the third in a row records an `ops_recovery` entry with
    `work_item_id` binding (never opening a `keep waiting` card in `items.jsonl`) and pauses
    retries until that recovery record is resolved."""
    if code in ("item_not_ready", "no_repo", "fetch_failed"):  # fetch_failed backs off in `env_health`
        return
    data = _load_failures(c.sr)
    rec = data.setdefault(item_id, {"count": 0})
    rec["count"] += 1
    rec["last"] = code
    if rec["count"] >= MAX_PREPARE_FAILURES and not rec.get("ops_recovery"):
        ref = c.items.ref(row)  # never the internal record id: redact() would mask it as <id>
        ops_rec = hitl.record_ops_recovery(
            c.sr,
            code=code or "prepare_failed",
            title=f"Item {ref} cannot be prepared ({code})",
            detail=(f"Preparing a run directory for item {ref} failed {rec['count']} times in a row "
                    f"(last: {code}). The autopilot pauses retrying it until recovered."),
            source="autopilot:prepare_failed",
            action="triage",
            work_item_id=item_id,
            run_id=row.get("run_id"),
            meta={"count": rec["count"], "ref": ref},
            now=getattr(c, "now", None) or c.items.now,
        )
        rec["ops_recovery"] = ops_rec["id"]
    _save_failures(c.sr, data)


def _blocked_items(sr: Path) -> set[str]:
    """Items the tick must not retry: their recovery/stop item is still open. A closed/resolved one resets the count."""
    data = _load_failures(sr)
    blocked, changed = set(), False
    open_ops_ids: set[str] | None = None
    for item_id, rec in list(data.items()):
        ops_id = rec.get("ops_recovery")
        hitl_id = rec.get("hitl")
        if not ops_id and not hitl_id:
            continue
        closed = False
        if ops_id:
            if open_ops_ids is None:
                try:
                    open_ops_ids = {r["id"] for r in hitl.list_ops_recovery(sr, status="open")}
                except Exception:  # noqa: BLE001
                    open_ops_ids = None
            if open_ops_ids is not None:
                closed = ops_id not in open_ops_ids
        elif hitl_id:
            try:
                closed = hitl.get(sr, hitl_id)["status"] != "open"
            except Exception:  # noqa: BLE001 - an unreadable item keeps the block
                closed = False
        if closed:
            del data[item_id]
            changed = True
        else:
            blocked.add(item_id)
    if changed:
        _save_failures(sr, data)
    return blocked


def _quota_refresh(sr: Path, sched_cfg: dict | None, now: dt.datetime, out: dict) -> None:
    """Refresh a missing or stale quota snapshot once per staleness window when balancing is on.

    Never fails the tick or blocks admission; per-pool probe errors stay in the snapshot and are
    surfaced as warnings.
    """
    import quota_runs
    if not sched_cfg or not quota_runs._balancing_on(sched_cfg):
        return
    if not quota_runs.snapshot_is_stale(quota_runs.load_snapshot(sr), sched_cfg, now):
        return
    try:
        refreshed = quota_runs.ensure_snapshot(sr, sched_cfg, now, refresh=True)
    except Exception as exc:  # noqa: BLE001 - a probe or lock error never blocks the tick
        out["warnings"].append(f"quota refresh failed: {type(exc).__name__}: {exc}")
        return
    out["quota_refreshed"] = True
    errors = (refreshed or {}).get("errors") or {}
    if errors:
        detail = ", ".join(f"{pool}: {msg}" for pool, msg in sorted(errors.items()))
        out["warnings"].append(f"quota refresh pool errors: {detail}")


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
    # Reserve the same kind that resume_due would claim, skipping full kinds.
    available = {k for k in ("background", "scheduled") if c.limit(k) > c.store.count(k)}
    slot = next((row["kind"] for rid in due["due"] if (row := c.store.get_run(rid))
                 and row["kind"] in available), None)
    if due.get("escalated") or slot:
        try:
            c.launcher(["run", "resume-due"], "resume-due")
        except OSError as exc:
            c.out["warnings"].append(f"resume-due not started: {exc}")
            return
        c.out["quota_resume"] = {"due": due["due"], "escalated": due["escalated"]}
        if slot:
            c.reserved[slot] += 1


def _holds_item(row: dict) -> bool:
    """True when an open run row blocks its work item from starting another run.

    A handled repro/prep row, a released run, or a manual run whose folder was cleaned
    via `save and remove` no longer holds the item.
    """
    ap = _ap(_sa(row))
    if ap.get("repro_done") or ap.get("prep_done"):
        return False
    if ap.get("custody") == "released":
        return False
    if row.get("status") == "manual" and ap.get("cleaned") and (ap.get("save") or {}).get("state") != "kept":
        return False
    return True


def _busy_rows(store: RunStore) -> dict[str, list[dict]]:
    """Open rows holding each work item, keyed by `work_item_ref`."""
    out: dict[str, list[dict]] = {}
    for s in OPEN_STATUSES:
        for r in _rows(store, s):
            ref = r.get("work_item_ref")
            if ref and _holds_item(r):
                out.setdefault(ref, []).append(r)
    return out


def _busy(store: RunStore) -> set:
    """Items an open row holds. Handled repro/prep, released, and cleaned manual rows hold nothing."""
    return set(_busy_rows(store))


def _unresolved_repos(resolve_repo: Callable[[str], Path | None] | None, item: dict) -> list[str]:
    """Return repo names listed on `item` that cannot be resolved (empty list when startable)."""
    repos = item.get("repos") or []
    if not repos:
        return []
    if resolve_repo is None:
        return [str(r) if r else "<empty>" for r in repos]
    unresolved: list[str] = []
    for r in repos:
        repo_name, _branch = store_model.parse_repo_ref(r) if isinstance(r, str) else ("", None)
        if not repo_name or resolve_repo(repo_name) is None:
            unresolved.append(str(r) if r else "<empty>")
    return unresolved


def _unstartable(resolve_repo: Callable[[str], Path | None] | None, item: dict) -> str | None:
    """Why the tick can never start `item` (a skip reason), None when all listed repos resolve (0 repos allowed)."""
    return "repo_not_resolvable" if _unresolved_repos(resolve_repo, item) else None


def _skip_counts_path(sr: Path) -> Path:
    return ap_dir(sr) / "skip-counts.json"


def _load_skip_counts(sr: Path) -> dict | None:
    """Per-item `repo_not_resolvable` skip counts; {} if missing, None if symlink or unreadable."""
    path = _skip_counts_path(sr)
    if path.is_symlink():
        _log(sr, "skip_counts_symlink", path=str(path))
        return None
    if not path.exists():
        return {}
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _save_skip_counts(sr: Path, data: dict) -> None:
    path = _skip_counts_path(sr)
    if path.is_symlink():
        _log(sr, "skip_counts_symlink", path=str(path))
        return
    if not data:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            _log(sr, "skip_counts_write_failed", path=str(path), error=f"{type(exc).__name__}: {exc}")
        return
    try:
        _write_private(path, json.dumps(data, ensure_ascii=False))
    except OSError as exc:
        _log(sr, "skip_counts_write_failed", path=str(path), error=f"{type(exc).__name__}: {exc}")


def _repo_unresolvable_notice(c: _Ctx, item: dict, unresolved: list[str], count: int) -> dict:
    """Open one non-blocking informational notice when an item repeatedly hits `repo_not_resolvable`."""
    item_id = item["id"]
    ref = None
    if c.items is not None and c.items.intake_label is not None:
        try:
            ref = c.items.intake_label(item_id)
        except Exception as exc:  # noqa: BLE001 - a naming problem never stops the tick
            _log(c.sr, "label_failed", item=item_id, error=f"{type(exc).__name__}: {exc}")
            ref = None
    ref = ref or item.get("number") or item.get("label") or item.get("alias") or item_id
    repos_text = ", ".join(unresolved)
    return c.items.post_notice(
        hitl_type="triage_decision",
        title=f"Item {ref} skipped: unresolved repo(s) ({repos_text})",
        body=(
            f"Item {ref} was skipped with `repo_not_resolvable` for {count} consecutive tick(s).\n"
            f"Unresolved repo(s): {repos_text}.\n"
            "The autopilot leaves it in the queue and keeps starting other valid items. "
            "Register/clone the missing repository or update the item's `repos` field to unblock it."
        ),
        work_item_id=item_id,
        origin={
            "kind": "notice",
            "source": "autopilot:repo_not_resolvable",
            "item": item_id,
            "repos": sorted(str(r) for r in (item.get("repos") or [])),
        },
        payload={
            "kind": "notice",
            "source": "autopilot:repo_not_resolvable",
            "work_item_ref": ref,
            "unresolved_repos": list(unresolved),
            "count": int(count),
        },
    )


def _record_repo_skip(c: _Ctx, item: dict, unresolved: list[str]) -> None:
    """Count a `repo_not_resolvable` skip once per tick per `(item_id, sorted(repos))`; notify at threshold."""
    item_id = item["id"]
    if item_id in c.repo_skip_checked:
        return
    c.repo_skip_checked.add(item_id)
    counts = c.get_skip_counts()
    if counts is None:
        return
    repos_key = sorted(str(r) for r in (item.get("repos") or []))
    prev = counts.get(item_id)
    if isinstance(prev, dict) and prev.get("repos") == repos_key:
        raw_count = prev.get("count")
        if isinstance(raw_count, bool):
            rec = {"repos": repos_key, "count": 1, "notified": False}
        else:
            try:
                parsed = int(raw_count or 0)
            except (TypeError, ValueError):
                rec = {"repos": repos_key, "count": 1, "notified": False}
            else:
                rec = dict(prev)
                rec["count"] = max(0, parsed) + 1
    else:
        rec = {"repos": repos_key, "count": 1, "notified": False}
    rec["last_tick"] = _iso(c.now)
    if rec["count"] >= REPO_UNRESOLVABLE_NOTICE_THRESHOLD and not rec.get("notified") and c.items is not None:
        notice = _repo_unresolvable_notice(c, item, unresolved, rec["count"])
        rec["notified"] = True
        rec["hitl"] = notice["id"]
        _log(c.sr, "repo_unresolvable_notice", item=item_id, repos=unresolved,
             count=rec["count"], hitl=notice["id"])
    counts[item_id] = rec
    _save_skip_counts(c.sr, counts)


def _reset_repo_skip(c: _Ctx, item_id: str) -> None:
    """Clear a stored `repo_not_resolvable` skip record once the item's repos resolve cleanly."""
    counts = c.get_skip_counts()
    if counts is None or item_id not in counts:
        return
    counts.pop(item_id, None)
    _save_skip_counts(c.sr, counts)


def _prep_deferral_state(c: _Ctx) -> tuple[dict[str, dict], dict, dict] | None:
    """Return `(prep_pending_by_id, prep_attempts, active_prep_rows)` when prep can run, else None."""
    if c.intake_prep_pending is None or c.intake_only:
        return None
    if int((c.cfg or {}).get("prep_max_concurrent", 2)) <= 0:
        return None
    attempts = _load_prep_attempts(c.sr)
    if attempts is None:
        return None
    try:
        pending = c.get_prep_pending() or []
    except Exception:  # noqa: BLE001 - never block repro/implement if prep queue is unreadable
        return None
    by_id = {item["id"]: item for item in pending if isinstance(item, dict) and item.get("id")}
    return by_id, attempts, _prep_rows(c.store)


def _should_defer_for_prep(c: _Ctx, item: dict, prep_cache: list) -> bool:
    """Defer 0-repo unprepped items so `_new_prep` discovers `repos` & `branch` before repro/implement."""
    if item.get("repos") or item.get("prep_state") not in (None, "none"):
        return False
    if c.intake_prep_pending is None or c.intake_only:
        return False
    if not prep_cache:
        prep_cache.append(_prep_deferral_state(c))
    state = prep_cache[0]
    if state is None:
        return False
    pending_by_id, attempts, active_rows = state
    prep_item = pending_by_id.get(item["id"])
    if prep_item is None:
        return False
    basis = prep_item.get("basis") or ""
    if any((_ap(_sa(r)).get("prep") or {}).get("basis") == basis for r in active_rows.get(item["id"], [])):
        return True
    prev = attempts.get(item["id"])
    if isinstance(prev, dict) and prev.get("basis") == basis:
        return False
    return True


def _pick(c: _Ctx, candidates: list[dict], busy: set, tried: set[str], *,
          defer_for_prep: bool = False,
          busy_rows: dict[str, list[dict]] | None = None) -> dict | None:
    """The first candidate not busy or tried whose listed repos (if any) all resolve; the others are
    skipped with a reason and added to `tried`."""
    prep_cache: list = []
    for item in candidates:
        item_id = item["id"]
        if item_id in tried:
            continue
        if item_id in busy:
            if busy_rows:
                holding = busy_rows.get(item_id) or []
                if holding and all(r.get("status") == "manual" for r in holding):
                    if not any(s.get("item") == item_id and s.get("reason") == "blocked_by_manual_run"
                               for s in c.out["skipped"]):
                        newest = sorted(holding, key=lambda r: (r.get("updated_at") or "", r["run_id"]))[-1]
                        c.out["skipped"].append({
                            "item": item_id,
                            "reason": "blocked_by_manual_run",
                            "run_id": newest["run_id"],
                        })
                    tried.add(item_id)
            continue
        unresolved = _unresolved_repos(c.resolve_repo, item)
        if unresolved:
            c.out["skipped"].append({"item": item_id, "reason": "repo_not_resolvable"})
            _record_repo_skip(c, item, unresolved)
            tried.add(item_id)
            continue
        _reset_repo_skip(c, item_id)
        if defer_for_prep and _should_defer_for_prep(c, item, prep_cache):
            c.out["skipped"].append({"item": item_id, "reason": "awaiting_prep"})
            tried.add(item_id)
            continue
        return item
    return None


def _parse_iso_epoch(raw: Any, default: float) -> float:
    if not raw:
        return default
    try:
        parsed = dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return default


def _schedule_sort_key(item: dict, *, lane_rank: int = 0, idx: int = 0) -> tuple[str, float, float, int, int]:
    """Unified fair scheduling order: effective priority (rule_match.priority > item.priority > P9),
    earlier `due`, earlier `received_at`, then deterministic lane/index tie-break."""
    rm = item.get("rule_match") if isinstance(item.get("rule_match"), dict) else {}
    prio = str(rm.get("priority") or item.get("priority") or "P9")
    due = _parse_iso_epoch(item.get("due"), float("inf"))
    received = _parse_iso_epoch(item.get("received_at"), float("inf"))
    return (prio, due, received, lane_rank, idx)


def _is_auto_start_repro(item: dict) -> bool:
    rm = item.get("rule_match")
    return isinstance(rm, dict) and (rm.get("auto_start") is True or bool(rm.get("by")))


def _launch_implement_candidate(c: _Ctx, picked: dict) -> str:
    run_id = f"run-{c.now.strftime('%Y%m%d%H%M%S')}-{os.urandom(3).hex()}"
    item_meta = {
        k: picked.get(k) for k in ("id", "alias", "legacy", "title", "type", "summary", "repos",
                                   "branch", "requirement_branches", "answers", "source", "ref",
                                   "links", "attachments")
        if picked.get(k) is not None
    }
    if "type" not in item_meta and _item_type(picked):
        item_meta["type"] = _item_type(picked)
    c.store.create_run(run_id, kind="background", status="queued", work_item_ref=picked["id"],
                       task_type="implement", start_args={"autopilot": {"item": item_meta}})
    result = _launch_row(c, c.store.get_run(run_id))
    if result in ("no_slot", "no_quota"):  # nothing happened yet: the row is not worth keeping
        c.store.delete_run(run_id)
    return result


def _new_background(c: _Ctx) -> None:
    ready = c.intake_ready
    if ready is None:
        return
    tried: set[str] = set(_blocked_items(c.sr))
    if c.intake_only and c.limit("background") - c.store.count("background") <= 0:
        c.out["skipped"].append({"item": c.intake_only, "reason": "no_slot"})
        return
    while c.limit("background") - c.store.count("background") > 0:
        busy_rows = _busy_rows(c.store)
        busy = set(busy_rows)
        if c.ready_items_once is not None:
            candidates = c.ready_items_once
            c.ready_items_once = None
        else:
            try:
                candidates = ready()
            except Exception as exc:  # noqa: BLE001
                c.out["warnings"].append(f"intake not readable: {type(exc).__name__}: {exc}")
                return
        if c.observed_ready_items is None:
            c.observed_ready_items = list(candidates)
        if c.observed_background_startable is None:
            skip = busy | tried
            c.observed_background_startable = sum(
                1 for i in candidates if i["id"] not in skip and not _unstartable(c.resolve_repo, i)
            )
        if c.intake_only:
            candidates = [i for i in candidates if c.intake_only in (i["id"], i.get("alias"))]
            if not candidates:
                c.out["skipped"].append({"item": c.intake_only, "reason": "item_not_ready"})
                return
            if candidates[0]["id"] in tried:
                c.out["skipped"].append({"item": c.intake_only, "reason": "blocked"})
                return
        picked = _pick(c, candidates, busy, tried, defer_for_prep=not c.intake_only, busy_rows=busy_rows)
        if picked is None:
            if c.intake_only and not any(s.get("item") == candidates[0]["id"] for s in c.out["skipped"]):
                c.out["skipped"].append({"item": candidates[0]["id"], "reason": "already_running"})
            return
        tried.add(picked["id"])
        result = _launch_implement_candidate(c, picked)
        if result == "no_slot":
            return
        if result == "no_quota":
            if c.intake_only:
                return
            continue
        if c.intake_only:  # one explicitly named item: exactly one attempt
            return


# -- reproducing bugs before anyone decides on them (IN-530896d6, D-52037868) ------------------------


def _attempts_path(sr: Path) -> Path:
    return ap_dir(sr) / "repro-attempts.json"


def _load_attempts(sr: Path) -> dict | None:
    """The items already tried; {} when there is no file yet, None when it cannot be read."""
    path = _attempts_path(sr)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def attempts_readable(sr: Path) -> bool:
    return _load_attempts(sr) is not None


def _repro_rows(store: RunStore) -> dict[str, list[dict]]:
    """The repro runs of every item, by item id."""
    out: dict[str, list[dict]] = {}
    for status in (*OPEN_STATUSES, "ready", "done", "failed"):
        for row in _rows(store, status):
            ap = _ap(_sa(row))
            if ap.get("repro") and not ap.get("repro_superseded"):
                out.setdefault(row.get("work_item_ref"), []).append(row)
    return out


def _used_attempts(item: dict, attempts: dict, rows: dict[str, list[dict]]) -> list[str]:
    """Run ids of the item's repro attempts, without those new information has released (`released`)."""
    runs = [r["run_id"] for r in rows.get(item["id"], [])]
    if item["id"] in attempts:
        rec = attempts[item["id"]]
        runs.append(str(rec.get("run_id")) if isinstance(rec, dict) else "unknown")
    return sorted(set(runs) - set(item.get("released") or []))


def _launch_repro_candidate(c: _Ctx, picked: dict, attempts: dict) -> str:
    run_id = f"run-{c.now.strftime('%Y%m%d%H%M%S')}-{os.urandom(3).hex()}"
    earlier = attempts.get(picked["id"])
    attempts[picked["id"]] = {"run_id": run_id, "at": _iso(c.now)}
    _write_private(_attempts_path(c.sr), json.dumps(attempts))
    c.store.create_run(run_id, kind="background", status="queued", work_item_ref=picked["id"],
                       task_type="repro", start_args={"autopilot": {"repro": {
                           k: picked.get(k) for k in ("id", "alias", "legacy", "title", "type", "summary", "repos",
                                                      "branch", "source", "ref", "links", "attachments", "requirement_branches", "basis")
                           if picked.get(k) is not None}}})
    result = _launch_row(c, c.store.get_run(run_id))
    if result in ("no_slot", "fetch_failed", "no_quota"):  # nothing happened: not an attempt
        c.store.delete_run(run_id)
        del attempts[picked["id"]]
        if earlier is not None:
            attempts[picked["id"]] = earlier
        _write_private(_attempts_path(c.sr), json.dumps(attempts))
    return result


def _new_repro(
    c: _Ctx,
    *,
    tried: set[str] | None = None,
    attempts: dict | None = None,
) -> None:
    """Every bug that waits for its reproduction gets one repro run, in the free background slots after
    fair work. The attempt is recorded before launch: a second one needs new information on the item."""
    pending = c.intake_repro_pending
    if pending is None:
        return
    if attempts is None:
        attempts = _load_attempts(c.sr)
        if attempts is None:  # never overwrite the record of what was tried
            c.out["warnings"].append(f"{_attempts_path(c.sr)} is unreadable; no repro run is started")
            return
    tried_set: set[str] = tried if tried is not None else set()
    while c.limit("background") - c.store.count("background") > 0:
        busy_rows = _busy_rows(c.store)
        busy = set(busy_rows)
        try:
            candidates = pending()
        except Exception as exc:  # noqa: BLE001
            c.out["warnings"].append(f"intake repro queue not readable: {type(exc).__name__}: {exc}")
            return
        rows = _repro_rows(c.store)
        tried_set |= {i["id"] for i in candidates if _used_attempts(i, attempts, rows)}
        picked = _pick(c, candidates, busy, tried_set, defer_for_prep=True, busy_rows=busy_rows)
        if picked is None:
            return
        tried_set.add(picked["id"])
        result = _launch_repro_candidate(c, picked, attempts)
        if result in ("no_slot", "no_quota"):
            return  # the other repositories' work goes on after a failing fetch


# -- automatic intake preprocessing (read-only research runs) ---------------------------------


def _prep_attempts_path(sr: Path) -> Path:
    return ap_dir(sr) / "prep-attempts.json"


def _load_prep_attempts(sr: Path) -> dict | None:
    """Tried prep items (`item_id -> {"basis", "run_id", "at"}`); {} if missing, None if unreadable."""
    path = _prep_attempts_path(sr)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _prep_rows(store: RunStore) -> dict[str, list[dict]]:
    """Unhandled prep rows by work_item_ref."""
    out: dict[str, list[dict]] = {}
    for status in (*OPEN_STATUSES, "ready"):
        for row in _rows(store, status):
            ap = _ap(_sa(row))
            if ap.get("prep") and not ap.get("prep_done"):
                out.setdefault(row.get("work_item_ref"), []).append(row)
    return out


def _active_prep_count(store: RunStore) -> int:
    return sum(
        1
        for status in ("queued", "running", "waiting", "interrupted")
        for row in _rows(store, status)
        if _ap(_sa(row)).get("prep") and not _ap(_sa(row)).get("prep_done")
    )


def _launch_prep_candidate(c: _Ctx, picked: dict, attempts: dict) -> str:
    run_id = f"run-{c.now.strftime('%Y%m%d%H%M%S')}-{os.urandom(3).hex()}"
    earlier = attempts.get(picked["id"])
    attempts[picked["id"]] = {"basis": picked.get("basis") or "", "run_id": run_id, "at": _iso(c.now)}
    _write_private(_prep_attempts_path(c.sr), json.dumps(attempts))
    prep_meta = {
        k: picked.get(k) for k in (
            "id", "alias", "legacy", "number", "full_number", "label", "title", "type", "status",
            "summary", "repos", "branch", "requester", "source", "ref", "links", "attachments", "prep_kind", "basis",
            "requirement_branches", "context", "stale_decision", "graph_decision_refs",
        ) if picked.get(k) is not None
    }
    c.store.create_run(
        run_id, kind="background", status="queued", work_item_ref=picked["id"],
        task_type="research", start_args={"autopilot": {"prep": prep_meta}},
    )
    result = _launch_row(c, c.store.get_run(run_id))
    if result in ("no_slot", "fetch_failed", "no_quota"):
        c.store.delete_run(run_id)
        if earlier is not None:
            attempts[picked["id"]] = earlier
        else:
            attempts.pop(picked["id"], None)
        _write_private(_prep_attempts_path(c.sr), json.dumps(attempts))
    return result


def _has_launchable_prep(c: _Ctx, attempts: dict) -> bool:
    if c.intake_prep_pending is None:
        return False
    try:
        candidates = c.get_prep_pending() or []
    except Exception:  # noqa: BLE001
        return False
    if not candidates:
        return False
    busy = _busy(c.store)
    active_rows = _prep_rows(c.store)
    for item in candidates:
        iid = item.get("id")
        if not iid or iid in busy:
            continue
        basis = item.get("basis") or ""
        prev = attempts.get(iid)
        if isinstance(prev, dict) and prev.get("basis") == basis:
            continue
        if any((_ap(_sa(r)).get("prep") or {}).get("basis") == basis for r in active_rows.get(iid, [])):
            continue
        return True
    return False


def _new_prep(c: _Ctx, *, tried: set[str] | None = None) -> None:
    """Start read-only `research` prep runs for unprepped/stale `work` intake items."""
    pending = c.intake_prep_pending
    if pending is None:
        return
    attempts = _load_prep_attempts(c.sr)
    if attempts is None:
        c.out["warnings"].append(f"{_prep_attempts_path(c.sr)} is unreadable; no prep run is started")
        return
    prep_cap = max(0, int((c.cfg or {}).get("prep_max_concurrent", 2)))
    if prep_cap == 0:
        return
    awaiting_ids = {
        s.get("item") for s in (c.out.get("skipped") or [])
        if isinstance(s, dict) and s.get("reason") == "awaiting_prep" and s.get("item")
    }

    def _is_blocking_prep(it: dict) -> bool:
        if it.get("id") in awaiting_ids:
            return True
        if it.get("repos"):
            return False
        rm = it.get("rule_match")
        return (it.get("status") == "ready" and it.get("auto_start") is True) or (
            it.get("status") == "intake"
            and isinstance(rm, dict)
            and (rm.get("auto_start") is True or bool(rm.get("by")))
        )

    def _awaiting_sort_key(it: dict) -> tuple[str, float, float, str]:
        rm = (
            it.get("rule_match")
            if it.get("status") == "intake" and isinstance(it.get("rule_match"), dict)
            else {}
        )
        prio = rm.get("priority") or it.get("priority") or "P9"
        due = _parse_iso_epoch(it.get("due"), float("inf"))
        epoch = _parse_iso_epoch(it.get("received_at"), float("inf"))
        return (str(prio), due, epoch, str(it.get("id") or ""))

    tried_set: set[str] = tried if tried is not None else set()
    while (c.limit("background") - c.store.count("background") > 0
           and _active_prep_count(c.store) < prep_cap):
        busy = _busy(c.store)
        try:
            candidates = c.get_prep_pending() or []
        except Exception as exc:  # noqa: BLE001
            c.out["warnings"].append(f"intake prep queue not readable: {type(exc).__name__}: {exc}")
            return
        awaiting = sorted(
            [it for it in candidates if _is_blocking_prep(it)],
            key=_awaiting_sort_key,
        )
        awaiting_set = {it.get("id") for it in awaiting}
        rest = [it for it in candidates if it.get("id") not in awaiting_set]
        ordered_candidates = [*awaiting, *rest] if awaiting else candidates
        active_rows = _prep_rows(c.store)
        picked = None
        for item in ordered_candidates:
            iid = item.get("id")
            if not iid or iid in busy or iid in tried_set:
                continue
            basis = item.get("basis") or ""
            prev = attempts.get(iid)
            if isinstance(prev, dict) and prev.get("basis") == basis:
                continue
            if any((_ap(_sa(r)).get("prep") or {}).get("basis") == basis for r in active_rows.get(iid, [])):
                continue
            picked = item
            break
        if picked is None:
            return
        tried_set.add(picked["id"])
        result = _launch_prep_candidate(c, picked, attempts)
        if result in ("no_slot", "no_quota"):
            return


def _run_fair_pass(
    c: _Ctx,
    *,
    blocked: set[str],
    tried_impl: set[str],
    tried_repro: set[str],
    tried_prep: set[str],
    repro_attempts: dict | None,
    prep_attempts: dict | None,
    prep_cap: int,
    prep_reserve_ref: list[int],
    skip_repro_quota: list[bool],
    skip_prep_quota: list[bool],
    ready_unreadable: list[bool],
) -> None:
    """Schedule ready `implement` items and auto-start / owner `--queue-repro` `repro` bugs fairly by
    unified priority + due + received_at (D-be0a6300). 0-repo unprepped candidates launch their lightweight
    `prep` run directly in their priority turn (respecting `prep_max_concurrent`)."""
    ready = c.intake_ready if not ready_unreadable[0] else None
    repro_pending = c.intake_repro_pending if repro_attempts is not None else None
    while c.limit("background") - c.store.count("background") > 0:
        busy_rows = _busy_rows(c.store)
        busy = set(busy_rows)
        ready_candidates: list[dict] = []
        if ready is not None:
            if c.ready_items_once is not None:
                ready_candidates = c.ready_items_once
                c.ready_items_once = None
            else:
                try:
                    ready_candidates = ready()
                except Exception as exc:  # noqa: BLE001
                    c.out["warnings"].append(f"intake not readable: {type(exc).__name__}: {exc}")
                    ready = None
                    ready_unreadable[0] = True
                    ready_candidates = []
            if ready is not None:
                if c.observed_ready_items is None:
                    c.observed_ready_items = list(ready_candidates)
                if c.observed_background_startable is None:
                    skip = busy | blocked
                    c.observed_background_startable = sum(
                        1 for i in ready_candidates if i["id"] not in skip and not _unstartable(c.resolve_repo, i)
                    )

        auto_repro: list[dict] = []
        if repro_pending is not None and repro_attempts is not None and not skip_repro_quota[0]:
            try:
                raw_repro = repro_pending()
            except Exception as exc:  # noqa: BLE001
                c.out["warnings"].append(f"intake repro queue not readable: {type(exc).__name__}: {exc}")
                repro_pending = None
                raw_repro = []
            if raw_repro:
                r_rows = _repro_rows(c.store)
                tried_repro |= {i["id"] for i in raw_repro if _used_attempts(i, repro_attempts, r_rows)}
                auto_repro = [i for i in raw_repro if _is_auto_start_repro(i)]

        merged: list[tuple[tuple[str, float, float, int, int], str, dict]] = []
        for idx, it in enumerate(ready_candidates):
            merged.append((_schedule_sort_key(it, lane_rank=0, idx=idx), "implement", it))
        for idx, it in enumerate(auto_repro):
            merged.append((_schedule_sort_key(it, lane_rank=1, idx=idx), "repro", it))
        merged.sort(key=lambda entry: entry[0])

        prep_cache: list = []
        progressed = False
        for _key, lane, item in merged:
            if lane == "repro" and skip_repro_quota[0]:
                continue
            item_id = item["id"]
            lane_tried = tried_impl if lane == "implement" else tried_repro
            if item_id in lane_tried:
                continue
            if item_id in busy:
                holding = busy_rows.get(item_id) or []
                if holding and all(r.get("status") == "manual" for r in holding):
                    if not any(s.get("item") == item_id and s.get("reason") == "blocked_by_manual_run"
                               for s in c.out["skipped"]):
                        newest = sorted(holding, key=lambda r: (r.get("updated_at") or "", r["run_id"]))[-1]
                        c.out["skipped"].append({
                            "item": item_id,
                            "reason": "blocked_by_manual_run",
                            "run_id": newest["run_id"],
                        })
                    lane_tried.add(item_id)
                continue
            unresolved = _unresolved_repos(c.resolve_repo, item)
            if unresolved:
                c.out["skipped"].append({"item": item_id, "reason": "repo_not_resolvable"})
                _record_repo_skip(c, item, unresolved)
                lane_tried.add(item_id)
                continue
            _reset_repo_skip(c, item_id)
            if _should_defer_for_prep(c, item, prep_cache):
                c.out["skipped"].append({"item": item_id, "reason": "awaiting_prep"})
                tried_impl.add(item_id)
                tried_repro.add(item_id)
                if (prep_attempts is not None and not skip_prep_quota[0]
                        and _active_prep_count(c.store) < prep_cap and prep_cache and prep_cache[0]):
                    pending_by_id, _att, active_prep_rows = prep_cache[0]
                    prep_item = pending_by_id.get(item_id)
                    if prep_item is not None:
                        basis = prep_item.get("basis") or ""
                        prev = prep_attempts.get(item_id)
                        already_tried = isinstance(prev, dict) and prev.get("basis") == basis
                        already_active = any(
                            (_ap(_sa(r)).get("prep") or {}).get("basis") == basis
                            for r in active_prep_rows.get(item_id, [])
                        )
                        if not already_tried and not already_active and item_id not in tried_prep:
                            tried_prep.add(item_id)
                            held = prep_reserve_ref[0]
                            if held:
                                c.reserved["background"] -= held
                                prep_reserve_ref[0] = 0
                            res = _launch_prep_candidate(c, prep_item, prep_attempts)
                            if res == "started":
                                progressed = True
                                break
                            if res == "no_quota":
                                skip_prep_quota[0] = True
                            elif held and _active_prep_count(c.store) == 0:
                                c.reserved["background"] += held
                                prep_reserve_ref[0] = held
                continue

            lane_tried.add(item_id)
            if lane == "implement":
                res = _launch_implement_candidate(c, item)
                if res == "no_slot":
                    return
                if res != "started":
                    continue
                progressed = True
                break
            else:
                res = _launch_repro_candidate(c, item, repro_attempts)
                if res == "no_slot":
                    return
                if res == "no_quota":
                    skip_repro_quota[0] = True
                    continue
                if res != "started":
                    continue
                progressed = True
                break
        if not progressed:
            return


def _new_fair_work(c: _Ctx) -> None:
    """Coordinate fair scheduling (`implement` + auto-start `repro` + inline `awaiting_prep`) with a
    guaranteed lightweight `prep` slot whenever `slots.background >= 2` and `prep_max_concurrent > 0`."""
    prep_cap = max(0, int((c.cfg or {}).get("prep_max_concurrent", 2)))
    prep_attempts = _load_prep_attempts(c.sr) if (c.intake_prep_pending is not None and prep_cap > 0) else None
    repro_attempts = _load_attempts(c.sr) if c.intake_repro_pending is not None else None
    repro_warned = False
    if c.intake_repro_pending is not None and repro_attempts is None:
        c.out["warnings"].append(f"{_attempts_path(c.sr)} is unreadable; no repro run is started")
        repro_warned = True

    raw_bg_limit = c.limit("background")
    if raw_bg_limit - c.store.count("background") <= 0:
        return
    prep_reserve = (
        1
        if (
            prep_cap > 0
            and raw_bg_limit >= 2
            and _active_prep_count(c.store) == 0
            and prep_attempts is not None
            and _has_launchable_prep(c, prep_attempts)
            and _has_quota_for_task_type(c, "research")
        )
        else 0
    )
    c.reserved["background"] += prep_reserve
    prep_reserve_ref = [prep_reserve]
    blocked = set(_blocked_items(c.sr))
    tried_impl: set[str] = set(blocked)
    tried_repro: set[str] = set()
    tried_prep: set[str] = set()
    skip_repro_quota = [False]
    skip_prep_quota = [False]
    ready_unreadable = [False]
    had_reserve_for_new_prep = False
    try:
        if (
            c.observed_background_startable is None
            and c.intake_ready is not None
            and c.limit("background") - c.store.count("background") <= 0
        ):
            busy_init = _busy(c.store)
            if c.ready_items_once is None:
                try:
                    c.ready_items_once = c.intake_ready()
                except Exception as exc:  # noqa: BLE001
                    c.out["warnings"].append(f"intake not readable: {type(exc).__name__}: {exc}")
                    c.ready_items_once = None
                    ready_unreadable[0] = True
            if c.ready_items_once is not None:
                if c.observed_ready_items is None:
                    c.observed_ready_items = list(c.ready_items_once)
                skip_init = busy_init | blocked
                c.observed_background_startable = sum(
                    1 for i in c.ready_items_once if i["id"] not in skip_init and not _unstartable(c.resolve_repo, i)
                )
        _run_fair_pass(
            c,
            blocked=blocked,
            tried_impl=tried_impl,
            tried_repro=tried_repro,
            tried_prep=tried_prep,
            repro_attempts=repro_attempts,
            prep_attempts=prep_attempts,
            prep_cap=prep_cap,
            prep_reserve_ref=prep_reserve_ref,
            skip_repro_quota=skip_repro_quota,
            skip_prep_quota=skip_prep_quota,
            ready_unreadable=ready_unreadable,
        )
        if not repro_warned and not skip_repro_quota[0]:
            _new_repro(c, tried=tried_repro, attempts=repro_attempts)
    finally:
        if prep_reserve_ref[0]:
            had_reserve_for_new_prep = True
            c.reserved["background"] -= prep_reserve_ref[0]
            prep_reserve_ref[0] = 0

    preps_before = _active_prep_count(c.store)
    if not skip_prep_quota[0]:
        _new_prep(c, tried=tried_prep)

    # If a reserved prep slot went unused (e.g., prep fetch failed or quota dried up), allow heavy work to use it.
    if (
        had_reserve_for_new_prep
        and _active_prep_count(c.store) == preps_before
        and c.limit("background") - c.store.count("background") > 0
    ):
        _run_fair_pass(
            c,
            blocked=blocked,
            tried_impl=tried_impl,
            tried_repro=tried_repro,
            tried_prep=tried_prep,
            repro_attempts=repro_attempts,
            prep_attempts=None,
            prep_cap=0,
            prep_reserve_ref=[0],
            skip_repro_quota=skip_repro_quota,
            skip_prep_quota=skip_prep_quota,
            ready_unreadable=ready_unreadable,
        )
        if not repro_warned and not skip_repro_quota[0]:
            _new_repro(c, tried=tried_repro, attempts=repro_attempts)


def _parse_prep_payload(text: str) -> dict | None:
    """Extract a single fenced JSON object (or bare JSON object) from stdout `last_result.text`."""
    if not isinstance(text, str) or not text.strip():
        return None
    blocks = re.findall(r"```(?:json)?\s*\n(.*?)\n```", text, re.DOTALL | re.IGNORECASE)
    if not blocks:
        blocks = re.findall(r"```(?:json)?\s*\n(.*?)```", text, re.DOTALL | re.IGNORECASE)
    candidates = list(reversed(blocks)) if blocks else [text.strip()]
    for raw_block in candidates:
        s = raw_block.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    # Fallback: try outermost braces if text had prose around a single JSON object.
    if not blocks and "{" in text and "}" in text:
        try:
            obj = json.loads(text[text.index("{"):text.rindex("}") + 1])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    return None


def _safe_prep_ref_dir(ref: Any) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(ref or "").strip()).strip("-.")
    if not cleaned or cleaned in (".", ".."):
        return "item"
    return cleaned


def _clip_str(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    s = " ".join(value.split()).strip()
    if not s:
        return None
    return s if len(s) <= limit else s[:limit - 1] + "…"


def _extract_discovered_repos_branch(
    raw: dict,
    *,
    resolve_repo: Callable[[str], Path | None] | None,
    sr: Path | None,
    out: dict | None,
    event_prefix: str,
    ref_key: str,
    ref_val: Any,
) -> tuple[list[str], str | None]:
    """Validate and deduplicate optional `repos` (via `resolve_repo`) and `branch` from agent output."""
    kept_repos: list[str] = []
    raw_repos = raw.get("repos")
    if isinstance(raw_repos, list):
        dedup_repos = list(dict.fromkeys(r.strip() for r in raw_repos if isinstance(r, str) and r.strip()))
        if resolve_repo is not None:
            dropped_repos: list[str] = []
            for r in dedup_repos:
                if resolve_repo(r) is not None:
                    kept_repos.append(r)
                else:
                    dropped_repos.append(r)
            if dropped_repos:
                if sr is not None:
                    _log(sr, f"{event_prefix}_dropped_repos", **{ref_key: ref_val}, repos=dropped_repos)
                if out is not None and isinstance(out.get("warnings"), list):
                    prefix = f"{ref_val}: " if event_prefix == "repro" and ref_val else ""
                    out["warnings"].append(
                        f"{prefix}{event_prefix} dropped unresolvable repo(s): {', '.join(dropped_repos)}"
                    )
        else:
            kept_repos = dedup_repos
    valid_branch: str | None = None
    raw_branch = raw.get("branch")
    if isinstance(raw_branch, str):
        b = raw_branch.strip()
        if b and not any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in b) and is_safe_branch_name(b):
            valid_branch = b
    return kept_repos, valid_branch


def _sanitize_prep_data(raw: dict, item: dict, rel_path: str, commits: dict | None, *,
                        resolve_repo: Callable[[str], Path | None] | None = None,
                        sr: Path | None = None, out: dict | None = None) -> dict | None:
    """Validate and project agent JSON output onto `work_items.PREP_KEYS` + `DIGEST_KEYS`."""
    import work_items as work_items_mod

    summary = _clip_str(raw.get("summary"), work_items_mod.PREP_SUMMARY_MAX)
    if not summary:
        return None
    ptype = raw.get("type")
    if ptype not in work_items_mod.PREP_TYPES:
        ptype = item.get("prep_kind") if item.get("prep_kind") in work_items_mod.PREP_TYPES else "feature"
    out_data: dict[str, Any] = {"type": ptype, "summary": summary, "path": rel_path}
    if raw.get("confidence") in work_items_mod.PREP_CONFIDENCE:
        out_data["confidence"] = raw["confidence"]
    repos, branch = _extract_discovered_repos_branch(
        raw, resolve_repo=resolve_repo, sr=sr, out=out,
        event_prefix="prep", ref_key="item", ref_val=item.get("id"),
    )
    if repos:
        out_data["repos"] = repos
    if branch:
        out_data["branch"] = branch
    merged_commits: dict[str, str] = {}
    if isinstance(commits, dict):
        for k, v in commits.items():
            if isinstance(k, str) and k and isinstance(v, str) and v:
                merged_commits[k] = v[:12]
    if isinstance(raw.get("commits"), dict):
        for k, v in raw["commits"].items():
            if isinstance(k, str) and k and isinstance(v, str) and v and k not in merged_commits:
                merged_commits[k] = v[:12]
    if merged_commits:
        out_data["commits"] = merged_commits
    raw_qs = raw.get("questions")
    if isinstance(raw_qs, list):
        qs = [q for q in (_clip_str(x, work_items_mod.PREP_QUESTION_CHARS) for x in raw_qs) if q][:work_items_mod.PREP_QUESTIONS_MAX]
        if qs:
            out_data["questions"] = qs
    if isinstance(raw.get("already_implemented"), bool):
        out_data["already_implemented"] = raw["already_implemented"]
    ev_str = _clip_str(raw.get("already_implemented_evidence"), 500)
    if ev_str:
        out_data["already_implemented_evidence"] = ev_str
    raw_ds = raw.get("decision_superseded")
    if isinstance(raw_ds, list):
        cleaned_ds: list[dict[str, str]] = []
        for entry in raw_ds[:10]:
            if isinstance(entry, str) and entry.strip():
                cleaned_ds.append({"old_decision": entry.strip()[:120], "new_decision": "", "reason": ""})
            elif isinstance(entry, dict):
                old_d = _clip_str(entry.get("old_decision"), 120)
                if old_d:
                    cleaned_ds.append({
                        "old_decision": old_d,
                        "new_decision": _clip_str(entry.get("new_decision"), 120) or "",
                        "reason": _clip_str(entry.get("reason"), 300) or "",
                    })
        if cleaned_ds:
            out_data["decision_superseded"] = cleaned_ds
    digest_in = dict(raw.get("digest")) if isinstance(raw.get("digest"), dict) else {}
    if "decision" not in digest_in and raw.get("suggested_decision") is not None:
        digest_in["decision"] = raw.get("suggested_decision")
    if "priority" not in digest_in and raw.get("suggested_priority") is not None:
        digest_in["priority"] = raw.get("suggested_priority")
    suggested_type = raw.get("item_type") or raw.get("kind")
    cur_type = _item_type(item)
    if "type" not in digest_in and suggested_type in work_items_mod.TYPES and suggested_type != cur_type:
        digest_in["type"] = suggested_type
    if "type" not in digest_in and digest_in.get("kind") in work_items_mod.TYPES:
        digest_in["type"] = digest_in.pop("kind")
    digest_out: dict[str, Any] = {}
    for k in ("group", "reason", "duplicate_of", "attach_to", "parent"):
        v = digest_in.get(k)
        if isinstance(v, str) and v.strip():
            digest_out[k] = v.strip()
    for k in work_items_mod.DIGEST_REF_LISTS:
        v = digest_in.get(k)
        if isinstance(v, list):
            refs = [r.strip() for r in v if isinstance(r, str) and r.strip()]
            if refs:
                digest_out[k] = refs
    for k, allowed in (
        ("type", work_items_mod.TYPES),
        ("priority", work_items_mod.PRIORITIES),
        ("decision", tuple(work_items_mod.DECISIONS)),
    ):
        if digest_in.get(k) in allowed:
            digest_out[k] = digest_in[k]
    if item.get("status") == "ready":
        digest_out.pop("decision", None)
        digest_out.pop("priority", None)
    if digest_out:
        out_data["digest"] = digest_out
    return out_data


def _write_prep_detail(sr: Path, safe_ref: str, raw: dict, item: dict, prep_data: dict) -> str:
    """Write `<state-root>/research/work-items/<safe_ref>/prep.md` safely inside `research/work-items/`."""
    base = (Path(sr) / "research" / "work-items").resolve()
    target = (base / safe_ref / "prep.md").resolve()
    if base not in target.parents:
        raise AutopilotError("unsafe prep detail path", "invalid")
    lines = [
        f"# {item.get('label') or item.get('alias') or item['id']} — {item.get('title') or ''}",
        "",
        f"- **Type:** {prep_data['type']}",
        f"- **Status:** {item.get('status') or 'intake'}",
    ]
    if prep_data.get("confidence"):
        lines.append(f"- **Confidence:** {prep_data['confidence']}")
    lines.extend(["", "## Summary", "", prep_data["summary"], ""])
    detail_md = raw.get("detail_markdown")
    if isinstance(detail_md, str) and detail_md.strip():
        lines.extend(["## Analysis", "", detail_md.strip()[:8000], ""])
    repro_steps = raw.get("repro_steps")
    if isinstance(repro_steps, str) and repro_steps.strip():
        lines.extend(["## Suggested Reproduction Steps", "", repro_steps.strip()[:2000], ""])
    if prep_data.get("questions"):
        lines.append("## Open Questions")
        lines.append("")
        lines.extend(f"{idx}. {q}" for idx, q in enumerate(prep_data["questions"], 1))
        lines.append("")
    if prep_data.get("already_implemented"):
        lines.extend(["## Already Implemented", "", prep_data.get("already_implemented_evidence") or "Yes", ""])
    if prep_data.get("decision_superseded"):
        lines.append("## Superseded Decisions")
        lines.append("")
        for d in prep_data["decision_superseded"]:
            newer = f" -> {d['new_decision']}" if d.get("new_decision") else ""
            reason = f": {d['reason']}" if d.get("reason") else ""
            lines.append(f"- {d.get('old_decision')}{newer}{reason}")
        lines.append("")
    if prep_data.get("digest"):
        lines.extend(["## Digest", "", "```json", json.dumps(prep_data["digest"], ensure_ascii=False, indent=2), "```", ""])
    _write_private(target, "\n".join(lines))
    return f"research/work-items/{safe_ref}/prep.md"


def _dedup_notice(items: _Items, deduped: list[dict]) -> dict | None:
    """Open one concise non-blocking notice summarizing auto-deduped intake items."""
    if not deduped:
        return None
    if len(deduped) == 1:
        r = deduped[0]
        title = f"Auto-deduped {r.get('ref') or r.get('id')} -> {r.get('target_ref') or r.get('target')}"
    else:
        title = f"Auto-deduped {len(deduped)} duplicate intake item(s)"
    lines = [
        f"- {r.get('ref') or r.get('id')} -> {r.get('target_ref') or r.get('target')} "
        f"({r.get('match_type') or 'dedup'}): {r.get('reason') or 'duplicate'}"
        for r in deduped
    ]
    return items.post_notice(
        hitl_type="triage_decision",
        title=title,
        body="\n".join(lines),
        origin={"kind": "notice", "source": "autopilot:dedup"},
        payload={
            "kind": "notice",
            "source": "autopilot:dedup",
            "count": len(deduped),
            "items": [
                {
                    "ref": str(r.get("ref") or r.get("id") or ""),
                    "target_ref": str(r.get("target_ref") or r.get("target") or ""),
                    "match_type": str(r.get("match_type") or "dedup"),
                    "reason": str(r.get("reason") or "duplicate"),
                }
                for r in deduped[:20]
            ],
        },
    )


def _auto_dedup(sr: Path, items: _Items, out: dict,
                intake_auto_dedup: Callable[..., Any] | None) -> None:
    """Run structural cross-ref duplicate detection before starting repro/prep/work runs."""
    if intake_auto_dedup is None:
        return
    try:
        deduped = intake_auto_dedup() or []
    except Exception as exc:  # noqa: BLE001 - auto-dedup failure never blocks the tick
        out["warnings"].append(f"intake auto-dedup failed: {type(exc).__name__}: {exc}")
        _log(sr, "auto_dedup_failed", error=f"{type(exc).__name__}: {exc}")
        return
    if deduped:
        out["auto_deduped"].extend(deduped)
        _dedup_notice(items, deduped)


def _nothing_to_do_notice(items: _Items, row: dict, outcome: dict, *, removed_worktree: bool = True,
                           follow_up_refs: list[str] | None = None) -> dict:
    """Open a concise non-blocking notice when a clean `nothing_to_do` run is auto-cleaned."""
    ref = items.ref(row)
    parts = []
    if outcome.get("summary"):
        parts.append(str(outcome["summary"]).strip())
    if outcome.get("evidence"):
        parts.append(f"Evidence: {str(outcome['evidence']).strip()}")
    if follow_up_refs:
        parts.append(f"Derived cleanup follow-up(s): {', '.join(follow_up_refs)}")
    tail = (
        "clean worktree was removed automatically."
        if removed_worktree
        else "no unsaved work remained."
    )
    parts.append(
        f"Run {row['run_id']} ({ref}) ended with nothing to do (0 unsaved commits, 0 uncommitted files); {tail}"
    )
    return items.post_notice(
        notify=False,
        hitl_type="triage_decision",
        title=f"Run {ref} finished: nothing to do (cleaned)",
        body="\n\n".join(parts),
        work_item_id=row.get("work_item_ref"),
        run_id=row["run_id"],
        origin={"kind": "notice", "source": "autopilot:nothing_to_do", "run_id": row["run_id"]},
        payload={
            "kind": "notice",
            "source": "autopilot:nothing_to_do",
            "work_item_ref": ref,
            "run_id": row["run_id"],
            "removed_worktree": bool(removed_worktree),
            "summary": str(outcome.get("summary") or "").strip()[:500],
        },
    )


_PREP_TRANSIENT_INTERNAL_CODES = failure_triage.TRANSIENT_INTERNAL_ERROR_CODES | frozenset({
    "transient_network",
    "prep_record_failed",
    "missing_summary",
    "malformed_json",
    "empty_response",
})


def _prep_transient_retries_path(sr: Path) -> Path:
    return ap_dir(sr) / "prep-transient-retries.json"


def _record_prep_failure(sr: Path, row: dict, item: dict, code: str, detail: str) -> None:
    """Record a failed prep attempt in unified `failure_triage`, auto-retrying transient internal errors."""
    if code in _PREP_TRANSIENT_INTERNAL_CODES:
        item_id = item.get("id")
        basis = str(item.get("basis") or "")
        retry_key = f"{item_id}:{basis}"
        rpath = _prep_transient_retries_path(sr)
        try:
            counts = json.loads(rpath.read_text(encoding="utf-8")) if rpath.is_file() else {}
            if not isinstance(counts, dict):
                counts = {}
        except (OSError, ValueError):
            counts = {}
        try:
            transient_n = int(counts.get(retry_key) or 0)
        except (TypeError, ValueError):
            transient_n = 0
        if transient_n < 2:
            counts[retry_key] = transient_n + 1
            _write_private(rpath, json.dumps(counts, ensure_ascii=False))
            attempts = _load_prep_attempts(sr)
            if isinstance(attempts, dict) and item_id in attempts:
                attempts.pop(item_id, None)
                _write_private(_prep_attempts_path(sr), json.dumps(attempts))
            _log(sr, "prep_transient_retry", run_id=row["run_id"], item=item_id,
                 code=code, attempt=transient_n + 1)
            return
        try:
            hitl.record_ops_recovery(
                sr,
                code=code,
                title=f"Prep transient retries exhausted ({code}) for {item.get('alias') or item_id or row['run_id']}",
                detail=detail or code,
                source="prep_failed",
                action="retries_exhausted",
                work_item_id=item_id,
                run_id=row["run_id"],
                meta={"basis": basis, "attempts": transient_n},
            )
        except Exception:  # noqa: BLE001 - best-effort ops channel never blocks tick
            pass
        _log(sr, "prep_transient_suppressed", run_id=row["run_id"], item=item_id, code=code)
        return
    try:
        cfg = autopilot_config.load(sr)
    except Exception:  # noqa: BLE001
        cfg = autopilot_config.DEFAULTS
    ref = item.get("label") or item.get("alias") or item.get("id")
    basis = str(item.get("basis") or row["run_id"])
    failure_triage.upsert_failure(
        sr,
        source="prep_failed",
        primary_id=item.get("id") or row["run_id"],
        episode=basis,
        code=code,
        work_item=item.get("id"),
        run_id=row["run_id"],
        error_code=code,
        error_detail=detail,
        failure_trace=[f"prep {row['run_id']} ({ref}) failed: {code} - {detail}"],
        max_replans=int(cfg.get("max_replans", 2)),
        max_diagnose_attempts=int(cfg.get("max_diagnose_attempts", 1)),
        reopen_replanning=True,
        meta={"basis": basis, "ref": ref},
    )


def _prep_finished(sr: Path, row: dict, status: str,
                   intake_prep_record: Callable[[str, dict], Any] | None, out: dict,
                   resolve_repo: Callable[[str], Path | None] | None = None,
                   items: _Items | None = None,
                   intake_auto_dedup: Callable[..., Any] | None = None,
                   intake_close_nothing_to_do: Callable[..., Any] | None = None,
                   intake_mark_stale_decision: Callable[..., Any] | None = None) -> bool:
    """Record a finished read-only prep run without opening H4/H6 or calling `intake_push`.

    Returns True only after `intake_prep_record` succeeds."""
    sa = _sa(row)
    ap = _ap(sa)
    item = ap["prep"]
    ref = item.get("label") or item.get("alias") or item["id"]
    succeeded = False
    if status != "ready":
        code = row.get("error_code") or status
        msg = f"{row['run_id']}: prep for {ref} ended {status} ({code})"
        out["warnings"].append(msg)
        _record_prep_failure(sr, row, item, code, msg)
    elif intake_prep_record is None:
        msg = f"{row['run_id']}: prep for {ref} could not be recorded (no intake_prep_record hook)"
        out["warnings"].append(msg)
        _record_prep_failure(sr, row, item, "no_prep_hook", msg)
    else:
        text = ((sa.get("last_result") or {}).get("text")) or ""
        raw = _parse_prep_payload(text)
        if raw is None:
            if not str(text).strip():
                msg = f"{row['run_id']}: prep for {ref} returned an empty response"
                out["warnings"].append(msg)
                _record_prep_failure(sr, row, item, "empty_response", msg)
            else:
                msg = f"{row['run_id']}: prep for {ref} returned malformed or missing JSON"
                out["warnings"].append(msg)
                _record_prep_failure(sr, row, item, "malformed_json", msg)
        else:
            safe_ref = _safe_prep_ref_dir(item.get("number") or item.get("alias") or item["id"])
            rel_path = f"research/work-items/{safe_ref}/prep.md"
            prep_data = _sanitize_prep_data(
                raw, item, rel_path, ap.get("commits"),
                resolve_repo=resolve_repo, sr=sr, out=out,
            )
            if prep_data is None:
                msg = f"{row['run_id']}: prep for {ref} lacked a valid summary"
                out["warnings"].append(msg)
                _record_prep_failure(sr, row, item, "missing_summary", msg)
            else:
                try:
                    _write_prep_detail(sr, safe_ref, raw, item, prep_data)
                    prep_rec = intake_prep_record(item["id"], prep_data)
                    succeeded = True
                    out["prepped"].append({"run_id": row["run_id"], "item": item["id"], "type": prep_data["type"]})
                    superseded_list = prep_data.get("decision_superseded") or []
                    auto_closed = False
                    if superseded_list:
                        if intake_mark_stale_decision is not None:
                            try:
                                stale_entries = [
                                    {
                                        "old_decision": d.get("old_decision") or "",
                                        "new_decision": d.get("new_decision") or "",
                                        "relation": "supersedes",
                                        **({"reason": d["reason"]} if d.get("reason") else {}),
                                    }
                                    for d in superseded_list if isinstance(d, dict) and d.get("old_decision")
                                ]
                                if stale_entries:
                                    intake_mark_stale_decision(
                                        item["id"], stale_entries,
                                        by="autopilot:prep", invalidate_prep=False,
                                    )
                                    out.setdefault("stale_decisions", []).append(
                                        {"run_id": row["run_id"], "item": item["id"], "decisions": stale_entries}
                                    )
                            except Exception as exc:  # noqa: BLE001
                                out["warnings"].append(
                                    f"{row['run_id']}: marking stale_decision for {ref} failed: {type(exc).__name__}: {exc}"
                                )
                    elif (prep_data.get("already_implemented") is True
                            and prep_data.get("confidence") == "high"
                            and not prep_data.get("questions")
                            and not (item.get("stale_decision") or [])
                            and prep_data.get("already_implemented_evidence")
                            and item.get("status") in ("intake", "ready")
                            and intake_close_nothing_to_do is not None):
                        try:
                            close_basis = item.get("basis")
                            if (isinstance(prep_rec, dict)
                                    and prep_rec.get("pre_basis") == close_basis
                                    and isinstance(prep_rec.get("prep"), dict)
                                    and prep_rec["prep"].get("basis")):
                                close_basis = prep_rec["prep"]["basis"]
                            closed = intake_close_nothing_to_do(
                                item["id"],
                                by="autopilot:prep",
                                summary=prep_data["summary"],
                                evidence=prep_data["already_implemented_evidence"],
                                allowed_statuses=("intake", "ready"),
                                reject_stale_decision=True,
                                expected_basis=close_basis,
                            )
                            if closed and closed.get("closed") is not False:
                                auto_closed = True
                                out.setdefault("auto_closed", []).append(
                                    {"run_id": row["run_id"], "item": item["id"], "reason_code": "already_implemented"}
                                )
                                if items is not None:
                                    _nothing_to_do_notice(
                                        items, row,
                                        {"summary": prep_data["summary"],
                                         "evidence": prep_data["already_implemented_evidence"]},
                                        removed_worktree=False,
                                    )
                        except Exception as exc:  # noqa: BLE001
                            out["warnings"].append(
                                f"{row['run_id']}: auto-close already_implemented for {ref} failed: {type(exc).__name__}: {exc}"
                            )
                    if intake_auto_dedup is not None and not superseded_list and not auto_closed:
                        try:
                            digest = prep_data.get("digest") or {}
                            target_ref = digest.get("duplicate_of") or digest.get("attach_to")
                            if (prep_data.get("confidence") == "high"
                                    and digest.get("decision") == "duplicate"
                                    and target_ref):
                                deduped = intake_auto_dedup(
                                    item_id=item["id"],
                                    target=target_ref,
                                    attach_to=digest.get("attach_to"),
                                    reason=digest.get("reason") or "High-confidence duplicate detected during prep",
                                ) or []
                                if deduped:
                                    out["auto_deduped"].extend(deduped)
                                    if items is not None:
                                        _dedup_notice(items, deduped)
                        except Exception as exc:  # noqa: BLE001 - auto-dedup failure never fails prep recording
                            out["warnings"].append(
                                f"{row['run_id']}: auto-dedup for {ref} failed: {type(exc).__name__}: {exc}"
                            )
                except Exception as exc:  # noqa: BLE001
                    msg = f"{row['run_id']}: recording prep for {ref} failed: {type(exc).__name__}: {exc}"
                    out["warnings"].append(msg)
                    _record_prep_failure(sr, row, item, "prep_record_failed", msg)
    if _inside(sr, row.get("worktree")):
        shutil.rmtree(row["worktree"], ignore_errors=True)
        if not Path(row["worktree"]).exists():
            _unbind_run_clones(sr, row, ap)
    return succeeded


def _exclude_git_paths(clone: Path, rel_paths: Iterable[str]) -> None:
    """Append relative paths to `<clone>/.git/info/exclude` idempotently, without following symlinks."""
    cleaned = [f"/{p.lstrip('/')}" for p in rel_paths if isinstance(p, str) and p.strip()]
    if not cleaned:
        return
    info = clone / ".git" / "info"
    if info.parent.is_symlink() or not info.parent.is_dir() or info.is_symlink():
        return
    try:
        info.mkdir(exist_ok=True)
        fd = os.open(str(info / "exclude"), os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NONBLOCK
                     | getattr(os, "O_NOFOLLOW", 0), 0o644)
        with os.fdopen(fd, "r+b", buffering=0) as fh:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                return
            existing = fh.read(1 << 20)
            existing_lines = set(existing.splitlines())
            to_add: list[bytes] = []
            for entry in dict.fromkeys(cleaned):
                bline = entry.encode("utf-8")
                if bline not in existing_lines:
                    existing_lines.add(bline)
                    to_add.append(bline)
            if to_add:
                prefix = b"\n" if existing and not existing.endswith(b"\n") else b""
                fh.write(prefix + b"\n".join(to_add) + b"\n")
    except OSError:
        pass  # the file then only counts as untracked


def _ignore_result(clone: Path) -> None:
    """Keep the result file out of `git add` and the unsaved-work count, through the clone's own exclude
    file. The clone may be an agent's work already, so no link in it is followed."""
    _exclude_git_paths(clone, [run_outcome.RESULT_FILE])


def _ignore_own_result(sr: Path, row: dict) -> None:
    """Before a resume: a clone made by an earlier loome does not ignore the result file yet."""
    if _inside(sr, row.get("worktree")):
        _ignore_result(Path(row["worktree"]))
        for entry in _repo_entries(row):
            if entry.get("clone") and _inside(sr, entry["clone"]):
                _ignore_result(Path(entry["clone"]))


def _outcome(sr: Path, row: dict) -> dict:
    """What the run says about its stop: its result file, else the host's recorded final message."""
    return run_outcome.build(_result_file(sr, row, run_outcome.RESULT_FILE), _sa(row).get("last_result"))


def _result_file(sr: Path, row: dict, name: str) -> dict | None:
    """The result file a run left in its clone's root: one regular file (no link, FIFO or hard link)
    holding a JSON object of at most MAX_RESULT_BYTES."""
    if not _inside(sr, row.get("worktree")):
        return None
    try:
        fd = os.open(str(Path(row["worktree"]) / name),
                     os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:  # a FIFO would block the tick
            os.close(fd)
            return None
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(MAX_RESULT_BYTES + 1)
        data = json.loads(raw.decode("utf-8")) if len(raw) <= MAX_RESULT_BYTES else None
        json.dumps(data, ensure_ascii=False).encode("utf-8")  # a lone surrogate could never be stored
    except (OSError, ValueError, RecursionError):  # RecursionError: nested too deep
        return None
    return data if isinstance(data, dict) else None


def _repro_result(sr: Path, row: dict) -> dict | None:
    return _result_file(sr, row, REPRO_RESULT)


def _needs_text(needs: Any) -> str:
    """The questions of a result's `needs` (a list of {"question", ...}; a plain text is taken too)."""
    parts = needs if isinstance(needs, list) else [needs]
    texts = [n.get("question") if isinstance(n, dict) else n for n in parts]
    return "; ".join(t.strip() for t in texts if isinstance(t, str) and t.strip())


def _repro_outcome(row: dict, status: str, result: dict | None, *,
                   resolve_repo: Callable[[str], Path | None] | None = None,
                   sr: Path | None = None, tick_out: dict | None = None) -> dict:
    """How a repro run ended: `outcome`, `run_id`, `commit` and what the run wrote about it.

    Only a run that finished, was refused nothing, and says itself that the bug did
    not reproduce, with what it tried, is `not_reproduced` (which declines the bug). Everything else that is
    no reproduction is `blocked` (the run says what it needs) or `failed` (with a `code`)."""
    ap = _ap(_sa(row))
    out: dict[str, Any] = {"run_id": row["run_id"], "commit": ap.get("commit"),
                           "basis": (ap.get("repro") or {}).get("basis")}
    if status != "ready":
        error = ((_sa(row).get("last_result") or {}).get("error") or {}).get("message")
        code = row.get("error_code") or ("no_result" if status == "done" else status)
        return {**out, "outcome": "failed", "code": code,
                **({"evidence": error} if error else {})}
    result = result or {}
    repos, branch = _extract_discovered_repos_branch(
        result, resolve_repo=resolve_repo, sr=sr, out=tick_out,
        event_prefix="repro", ref_key="run_id", ref_val=row["run_id"],
    )
    if repos:
        out["repos"] = repos
    if branch:
        out["branch"] = branch
    result = {**result, "needs": _needs_text(result.get("needs"))}
    for key, limit in (("evidence", MAX_EVIDENCE), ("environment", MAX_RESULT_NOTE), ("needs", MAX_RESULT_NOTE)):
        if isinstance(result.get(key), str) and result[key].strip():
            out[key] = result[key].strip()[:limit]
    said = result.get("outcome")
    if said is None and result.get("reproduced") is True:  # a run started with the earlier prompt
        said = "reproduced"
    if said == "reproduced" and out.get("evidence"):
        return {**out, "outcome": "reproduced"}
    if said == "blocked" and out.get("needs"):
        return {**out, "outcome": "blocked"}
    if _sa(row).get("denials"):
        return {**out, "outcome": "failed", "code": "denied"}
    if said == "not_reproduced" and out.get("evidence"):
        return {**out, "outcome": "not_reproduced"}
    # The earlier prompt's `reproduced: false` did not tell "does not happen" from "could not run it".
    return {**out, "outcome": "failed", "code": "unclear" if result.get("reproduced") is False else "no_result"}


def _repro_guidance_path(sr: Path) -> Path:
    return ap_dir(sr) / "repro-guidance.json"


def _store_repro_guidance(sr: Path, item_id: str, guidance: str) -> None:
    if not item_id or not guidance:
        return
    path = _repro_guidance_path(sr)
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[item_id] = guidance[:600]
    _write_private(path, json.dumps(data, ensure_ascii=False))


def _pop_repro_guidance(sr: Path, item_id: str) -> str | None:
    path = _repro_guidance_path(sr)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or item_id not in data:
        return None
    val = data.pop(item_id, None)
    _write_private(path, json.dumps(data, ensure_ascii=False))
    return str(val) if isinstance(val, str) and val.strip() else None


def _record_repro_failure(sr: Path, row: dict, item: dict, result: dict, *, source: str) -> dict:
    try:
        cfg = autopilot_config.load(sr)
    except Exception:  # noqa: BLE001
        cfg = autopilot_config.DEFAULTS
    ref = item.get("alias") or item.get("id") or row["run_id"]
    code = str(result.get("code") or result.get("outcome") or source)
    detail = str(result.get("evidence") or result.get("needs") or code)
    return failure_triage.upsert_failure(
        sr,
        source=source,
        primary_id=item.get("id") or row["run_id"],
        episode=row["run_id"],
        code=code,
        work_item=item.get("id"),
        run_id=row["run_id"],
        error_code=code,
        error_detail=detail,
        failure_trace=[f"repro {row['run_id']} ({ref}): outcome={result.get('outcome')} code={code}"],
        max_replans=int(cfg.get("max_replans", 2)),
        max_diagnose_attempts=int(cfg.get("max_diagnose_attempts", 1)),
        reopen_replanning=True,
        meta={
            "repro_result": result,
            "ref": ref,
            "basis": item.get("basis"),
            "repos": list(item.get("repos") or []),
            **({"branch": item.get("branch")} if item.get("branch") else {}),
        },
    )


def _repro_finished(sr: Path, store: RunStore, items: _Items, row: dict, status: str,
                    intake_repro: Callable[[str, dict], Any] | None, out: dict,
                    resolve_repo: Callable[[str], Path | None] | None = None) -> list[str]:
    """Record how a repro run ended on its intake item: a reproduction lets the rule or the owner decide,
    `not_reproduced` routes through Option A AI diagnosis before declining (D-53ea2c52), and failed/blocked
    runs open a notice or route to failure triage when left without an owner question."""
    ap = _ap(_sa(row))
    item = ap["repro"]
    ref = item.get("alias") or item["id"]
    result = _repro_outcome(
        row, status, _repro_result(sr, row) if status == "ready" else None,
        resolve_repo=resolve_repo, sr=sr, tick_out=out,
    )
    ap["repro_outcome"] = result  # kept on the run, so `_settle_repro` can record it after a failure
    reason = None
    if result["outcome"] == "not_reproduced":
        ap["repro_option_a_pending"] = True
        _record_repro_failure(sr, row, item, result, source="repro_not_reproduced")
    elif intake_repro is None:
        reason = "The result of the repro run could not be recorded (no work-item hook)."
    else:
        try:
            res = intake_repro(item["id"], result) or {}
            _repro_out(out, row["run_id"], item["id"], result, res)
            if _nobody_asked(result, res):
                reason = _repro_reason(result)
            elif result["outcome"] == "failed" and res.get("status") != "declined":
                _record_repro_failure(sr, row, item, result, source="repro_failed")
        except Exception as exc:  # noqa: BLE001 - e.g. the store is locked
            out["warnings"].append(f"{row['run_id']}: recording the repro result of {ref} failed: "
                                   f"{type(exc).__name__}: {exc}")
            reason = f"Recording the result of the repro run failed ({type(exc).__name__})."
    if _inside(sr, row.get("worktree")):
        shutil.rmtree(row["worktree"], ignore_errors=True)
        if not Path(row["worktree"]).exists():
            _unbind_run_clones(sr, row, ap)
    return [_repro_notice(items, row["run_id"], ref, reason)] if reason else []


def _nobody_asked(result: dict, res: dict) -> bool:
    """Whether a recorded result leaves the item open while its question does not go to the owner."""
    return result["outcome"] != "reproduced" and res.get("status") != "declined" and not res.get("asks_owner")


def _repro_notice(items: _Items, run_id: str, ref: str, reason: str) -> str:
    notice = items.post_notice(
        hitl_type="triage_decision", title=f"Bug {ref} was not reproduced automatically",
        body=(f"{reason} Run {run_id}; the autopilot does not try again by itself. Add what is missing with "
              f"`delivery.py work-item edit {ref} --review --note … --by <who>` to allow one more attempt, "
              f"or record a reproduction yourself with `work-item repro`."),
        payload={
            "kind": "repro_notice",
            "run_id": run_id,
            "work_item_ref": ref,
            "reason": reason,
            "choice_effects": {
                "noted": {"label": "知道了", "effect": "仅确认已知晓；真正的分拣决定需另做。", "reversible": True, "next": "无"},
            },
        },
        urgency="normal", origin={**_item_origin(run_id), "kind": hitl.ORIGIN_NOTICE},
        gate="H1", work_item_id=ref, run_id=run_id)
    return notice["id"]


def _repro_out(out: dict, run_id: str, item_id: str, result: dict, res: dict) -> None:
    """Report a recorded repro result in the tick's output."""
    if res.get("recorded") is False:
        return
    entry = {"run_id": run_id, "item": item_id}
    if result["outcome"] == "reproduced":
        out.setdefault("reproduced", []).append(entry)
    elif res.get("status") == "declined":
        out.setdefault("auto_declined", []).append(entry)
    else:
        out.setdefault("repro_open", []).append(
            {**entry, **{k: result[k] for k in ("outcome", "code", "needs") if result.get(k)}}
        )


def _repro_reason(result: dict) -> str:
    import work_items as work_items_mod

    said = f" It reported: {work_items_mod.run_text(result['evidence'][:500])}" if result.get("evidence") else ""
    if result["outcome"] == "blocked":
        return f"The repro run was blocked; it needs: {work_items_mod.run_text(result['needs'])}.{said}"
    if result["outcome"] == "not_reproduced":
        return ("The repro run could not reproduce it, but the item changed since the run started (or its start "
                f"state is unknown), so it was not declined.{said}")
    return f"The repro run gave no answer ({result['code']}).{said}"


def _settle_repro(sr: Path, store: RunStore, items: _Items, out: dict, pending: Callable[[], list[dict]] | None,
                  intake_repro: Callable[[str, dict], Any] | None) -> None:
    """Record the result of a repro attempt whose item still waits for it: recording it failed, the run
    row is gone, or the attempt is older than results on the item. Without this the item would wait forever."""
    attempts = _load_attempts(sr)
    if pending is None or intake_repro is None or attempts is None:
        return
    rows = _repro_rows(store)
    for item in pending():
        used = _used_attempts(item, attempts, rows)
        mine = {r["run_id"]: r for r in rows.get(item["id"], []) if r["run_id"] in used}
        if not used or any(not _ap(_sa(r)).get("repro_done") and r["status"] in (*OPEN_STATUSES, "ready")
                           for r in mine.values()):
            continue
        row = mine.get(used[-1]) or {"run_id": used[-1], "status": "ready"}
        src_ap = _ap(_sa(row))
        if src_ap.get("repro_option_a_pending") or src_ap.get("repro_option_a_settled") in ("hitl", "replan", "suppressed"):
            continue
        result = src_ap.get("repro_outcome") or _repro_outcome(
            row, row["status"], None)
        try:
            res = intake_repro(item["id"], result) or {}
            _repro_out(out, row["run_id"], item["id"], result, res)
            # A row `_repro_finished` handled has its notice; only a vanished run's result has none yet.
            if _nobody_asked(result, res) and not _ap(_sa(row)).get("repro_done"):
                _repro_notice(items, row["run_id"], item.get("alias") or item["id"], _repro_reason(result))
        except Exception as exc:  # noqa: BLE001 - the next tick tries again
            out["warnings"].append(f"{row['run_id']}: recording the repro result of {item['id']} failed: "
                                   f"{type(exc).__name__}: {exc}")


def _raise_denials(row: dict, sa: dict, items: _Items, out: dict) -> list[str]:
    """Denied requests of a finished run: one hard GATE item for the gated ones; returns its id.

    Every denial stays on the run record (`start_args.denials`) and in `out["denials"]`. Shape-only
    denials (SKIP) raise nothing; unclassified ones wait for the daily summary."""
    ap = _ap(sa)
    every = [d for d in sa.get("denials") or [] if isinstance(d, dict)]
    # A resumed run keeps its earlier denials on the record; only the ones not raised yet are processed.
    seen = min(int(ap.get("denials_seen") or 0), len(every))
    ap["denials_seen"] = len(every)
    denials = [{**d, "_class": classify_denial(d), "_idx": seen + i} for i, d in enumerate(every[seen:])]
    out["denials"].extend({"run_id": row["run_id"], "tool": d.get("tool"), "class": d["_class"],
                           **({"kind": d["kind"]} if d.get("kind") else {})} for d in denials)
    unknown = [d for d in denials if d["_class"] == "UNKNOWN"]
    if unknown:
        _summary_add(items.sr, row, items.ref(row), _iso(items.now)[:10], unknown)
    raised = [d for d in denials if d["_class"] in ("EQ", "GATE")]
    return [items.gate(row, raised)["id"]] if raised else []


def _self_apply(
    self_apply: Callable[..., dict | None] | None,
    repo: str,
    branch: str,
    *,
    name: str | None = None,
    repo_name: str | None = None,
) -> dict | None:
    """The self-apply hook's result for a ready branch (None: not loome's repository, the owner accepts)."""
    if self_apply is None:
        return None
    resolved_name = name if name is not None else repo_name
    try:
        if _is_real_self_apply_for_tick(self_apply):
            return self_apply(repo, branch, name=resolved_name)
        return self_apply(repo, branch)
    except Exception as exc:  # noqa: BLE001 - a failed apply falls back to the acceptance item
        return {"ok": False, "code": "apply_error", "detail": f"{type(exc).__name__}: {exc}"}


def _accepts_kwarg(fn: Callable[..., Any], kwarg: str) -> bool:
    """True when `fn` accepts `kwarg` as a keyword argument (explicitly or via `**kwargs`)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == kwarg and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _accept(accept: Callable[..., dict | None] | None, row: dict, entry: dict) -> dict | None:
    """The acceptance hook's result for a ready branch (None: a person accepts it)."""
    if accept is None:
        return None
    try:
        item_id = _ap(_sa(row))["item"]["id"]
        name = entry.get("name")
        if name and _accepts_kwarg(accept, "name"):
            return accept(item_id, entry["repo"], entry["branch"], entry["base"], name=name)
        return accept(item_id, entry["repo"], entry["branch"], entry["base"])
    except Exception as exc:  # noqa: BLE001 - a failed acceptance falls back to the person
        return {"ok": False, "code": "accept_error", "detail": f"{type(exc).__name__}: {exc}"}


def _accept_many(accept: Callable[[str, str, str, str], dict | None] | None, row: dict,
                 changed: list[dict]) -> dict | None:
    """Run acceptance/pre-review per changed repo; returns None when `auto_accept` is explicitly disabled
    or non-work_item, else propagates `pre_review`/`review_gate` when any entry requires human acceptance."""
    if accept is None:
        return None
    reviews: list[str] = []
    pre_review = False
    review_gate_val: str | None = None
    for entry in changed:
        res = _accept(accept, row, entry)
        if res is None or res.get("ok") is not True:
            return res
        if res.get("pre_review"):
            pre_review = True
        if res.get("review_gate") == "required":
            review_gate_val = "required"
        if res.get("review"):
            reviews.append(res["review"])
    out: dict[str, Any] = {"ok": True, "review": reviews[-1] if reviews else None, "reviews": reviews}
    if pre_review:
        out["pre_review"] = True
    if review_gate_val:
        out["review_gate"] = review_gate_val
    return out


def _review_info_from_result(res: dict | None, *, is_applied: bool = False) -> dict[str, Any] | None:
    """Extract normalized review metadata (`review_status`, `review_path`, `review_summary`).

    For `self_apply` (`is_applied=True`), `res["review"]` is attached after `review_gate` passes
    clean, so non-`review_*` failures in Stage B (such as `push_failed`, `install_failed`,
    `sync_failed`, `merge_failed`, `main_moved`, or `fetch_failed`) keep `review_status="clean"`
    instead of misclassifying the review as failed.
    """
    if not isinstance(res, dict):
        return None
    code = str(res.get("code") or "")
    has_review = bool(res.get("review"))
    is_review_code = code.startswith("review_")
    is_pre_review = bool(res.get("pre_review"))
    if not (is_pre_review or has_review or is_review_code):
        return None
    if res.get("ok") is True:
        status = "clean"
        summary = hitl.redact(str(res.get("detail") or "clean").strip(), 500)
    elif is_applied and has_review and not is_review_code:
        status = "clean"
        summary = "clean"
    else:
        status = "must_fix" if code == "review_must_fix" else "failed"
        summary = hitl.redact(str(res.get("detail") or code or "review failed").strip(), 500)
    info: dict[str, Any] = {"review_status": status, "review_summary": summary}
    rev_path = res.get("review")
    if isinstance(rev_path, str) and rev_path.strip():
        clean_path = hitl.sanitize_binding_value(rev_path.strip(), 200)
        if clean_path:
            info["review_path"] = clean_path
    return info


def _auto_continue_settings(cfg: dict | None) -> tuple[bool, int]:
    """Return `(enabled, max_attempts)` for auto-continuing unfinished `ready` runs."""
    default_max = autopilot_config.DEFAULTS["auto_continue"]["max_attempts"]
    ac = (cfg or {}).get("auto_continue")
    if not isinstance(ac, dict):
        return True, default_max
    enabled = bool(ac.get("enabled", True))
    raw_max = ac.get("max_attempts", default_max)
    if isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max < 0:
        max_attempts = default_max
    else:
        max_attempts = raw_max
    return enabled, max_attempts


def _auto_continue_head_sha(row: dict, ap: dict, entries: list[dict] | None = None) -> str:
    """Deterministic HEAD SHA(s) for anti-loop comparison; empty string for plain workspaces."""
    if _is_plain_workspace(row, ap):
        return ""
    parts: list[str] = []
    for entry in (entries if entries is not None else _repo_entries(row, ap)):
        clone = entry.get("clone")
        if not clone:
            continue
        proc = _git(clone, "rev-parse", "HEAD", timeout=15)
        sha = proc.stdout.strip() if proc is not None and proc.returncode == 0 else ""
        if sha:
            parts.append(f"{entry.get('name') or entry.get('repo') or ''}:{sha}")
    return "|".join(parts)


def read_review_must_fix_items(sr: Path, rel_path: str | None) -> list[dict[str, str]]:
    """Safely read bounded, redacted structured `must_fix` dicts from a kept review JSON under `sr`."""
    if not isinstance(rel_path, str) or not rel_path.strip() or Path(rel_path).is_absolute():
        return []
    base = Path(sr).resolve()
    raw_target = base / rel_path
    try:
        wake.check_no_symlinks_under(base, raw_target)
    except OSError:
        return []
    target = raw_target.resolve()
    if base not in target.parents:
        return []
    try:
        fd = os.open(str(raw_target), os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            os.close(fd)
            return []
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(AUTO_CONTINUE_MAX_REVIEW_BYTES + 1)
        if len(raw) > AUTO_CONTINUE_MAX_REVIEW_BYTES:
            return []
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return []
    verdict = data.get("verdict") if isinstance(data, dict) else None
    found = verdict.get("must_fix") if isinstance(verdict, dict) else None
    if not isinstance(found, list) or not found:
        return []
    out: list[dict[str, str]] = []
    for item in found[:20]:
        if not isinstance(item, dict):
            continue
        loc = hitl.redact(str(item.get("location") or "").strip(), 200)
        issue = hitl.redact(str(item.get("issue") or "").strip(), 600)
        if loc or issue:
            out.append({"location": loc, "issue": issue})
    return out


def _read_review_must_fix(sr: Path, rel_path: str | None) -> str:
    """Safely read bounded, redacted `must_fix` findings from a kept review JSON under `sr`."""
    return _format_must_fix_items(read_review_must_fix_items(sr, rel_path))


def _auto_continue_prompt(reason: str, attempt: int, max_attempts: int, outcome: dict,
                          detail: str = "", findings: str = "",
                          review_path: str | None = None) -> str:
    """Build the continuation prompt injected into the next turn of an unfinished `ready` run."""
    header = (
        f"Automatic continuation ({attempt}/{max_attempts}): this run is not being sent for H4 "
        "acceptance yet because work or automatic verification is still incomplete."
    )
    rules = (
        "Rules stay the same: do not push, merge, deploy, or send anything outside this worktree."
        if reason == "rebase_conflict"
        else (
            "Rules stay the same: do not push, merge, deploy, or send anything outside this worktree. "
            "Add new commit(s) locally on the branch you are on (do NOT amend or rebase earlier commits), "
            "and re-run the relevant tests."
        )
    )
    if reason == "left":
        left_lines = "\n".join(f"- {x}" for x in (outcome.get("left") or []))
        body = (
            "Your previous result reported `outcome: \"done\"` with unfinished item(s) still in `left`:\n"
            f"{left_lines}\n\n"
            "Complete every remaining local implementation, test, or verification item above. "
            "If any listed item is actually an intentionally forbidden handoff action (push, merge, deploy, "
            "external send) rather than unfinished local work, do NOT perform it — omit it from `left` "
            "(set `left: []` when all local work and tests are complete)."
        )
    elif reason == "rebase_conflict":
        shown = hitl.redact((detail or "").strip(), AUTO_CONTINUE_MAX_DETAIL) or "(no conflict detail captured)"
        body = (
            "Automatic self-apply rebase conflicted with the latest base branch (`rebase_conflict`):\n"
            f"{shown}\n\n"
            "The latest base branch has already been fetched into this remoteless worktree as `refs/loome/rebase-base`. "
            "Run `git rebase refs/loome/rebase-base` directly inside this worktree (do NOT run `git fetch`, "
            "do NOT add git remotes, and do NOT create `refs/remotes/*`), "
            "resolve all merge conflicts preserving both sides' intent, re-run the affected tests to verify, "
            "commit cleanly, and report `left: []` when done."
        )
    elif reason == "check_timeout":
        shown = hitl.redact((detail or "").strip(), AUTO_CONTINUE_MAX_DETAIL) or "(no output captured)"
        body = (
            "Automatic self-apply check timed out (`check_timeout`):\n"
            f"{shown}\n\n"
            "Diagnose WHY the check timed out (e.g., slow/hanging/inappropriate test cases, missing test mapping "
            "in `dev/loome-project.json`, excessive test scope, or genuine timeout threshold), remediate the root "
            "cause, re-run the affected tests to verify they pass, commit your changes, and report `left: []` when done."
        )
    elif reason == "check_failed":
        shown = hitl.redact((detail or "").strip(), AUTO_CONTINUE_MAX_DETAIL) or "(no output captured)"
        body = (
            "Automatic self-apply check (`dev/check.sh --changed`) failed (`check_failed`):\n"
            f"{shown}\n\n"
            "Diagnose WHY the check failed (failing tests, missing/broken test mapping, or regression), "
            "remediate the root cause, verify locally, commit your changes, "
            "and report `left: []` when done."
        )
    elif reason in ("review_must_fix", "accept_review_must_fix"):
        source = "acceptance review" if reason == "accept_review_must_fix" else "self-apply independent review"
        shown = findings or hitl.redact((detail or "").strip(), AUTO_CONTINUE_MAX_DETAIL) or "(no details captured)"
        body = (
            f"Automatic {source} returned `review_must_fix`:\n"
            f"{shown}\n\n"
            "Fix every must-fix finding above (including requested tests if any), verify locally, "
            "commit your changes, and report `left: []` when done."
        )
    else:
        shown = findings or hitl.redact((detail or "").strip(), AUTO_CONTINUE_MAX_DETAIL) or "(no details captured)"
        body = (
            f"Automatic verification returned `{reason}`:\n"
            f"{shown}\n\n"
            "Fix every reported issue above, verify locally, commit your changes, "
            "and report `left: []` when done."
        )
    if review_path:
        body = f"{body}\n\nReview record: {review_path}"
    return "\n\n".join([header, body, rules])


def _maybe_auto_continue(sr: Path, store: RunStore, row: dict, sa: dict, ap: dict,
                         cfg: dict | None, out: dict, now: dt.datetime | None, *,
                         reason: str, detail: str = "", findings: str = "",
                         brought_entries: list[dict] | None = None,
                         gate_raised: bool = False,
                         max_attempts_override: int | None = None,
                         attempt_count: int | None = None,
                         attempt_override: int | None = None,
                         track_attempts: bool = True,
                         prompt_override: str | None = None,
                         allow_restart: bool = False,
                         resume_reason: str = "auto_continue",
                         review_path: str | None = None,
                         ap_updates: dict | None = None,
                         skip_reason_out: list[str] | None = None) -> str:
    """Re-queue a `ready` item run to keep working when `left` is non-empty or check/review failed.

    Returns `"continued"` when the run was re-queued (caller must skip `_remove_clone` and H4),
    `"transition_failed"` when `store.transition` lost a custody race (caller must `continue`
    without touching the clone or opening H4), or `"not_continued"` so the caller falls back to
    the normal H4/H6 path. Never bypasses hard gates, `asks`, `nothing_to_do`, `applied.sha`,
    `auto_continue.enabled: false`, `max_attempts`, or loop detection."""
    def _skip(why: str) -> str:
        ap["auto_continue_blocked_reason"] = why
        if skip_reason_out is not None:
            skip_reason_out.append(why)
        return "not_continued"

    enabled, cfg_max_attempts = _auto_continue_settings(cfg)
    max_attempts = max_attempts_override if max_attempts_override is not None else cfg_max_attempts
    if not enabled:
        return _skip("auto_continue_disabled")
    if max_attempts <= 0:
        return _skip("max_retries_exhausted")
    outcome = ap.get("outcome") or {}
    if gate_raised:
        return _skip("gate_raised")
    asks = run_outcome.asks(outcome)
    if asks:
        return _skip(f"outcome_asks:{asks}")
    if outcome.get("outcome") == "nothing_to_do":
        return _skip("nothing_to_do")
    custody = ap.get("custody")
    if custody in ("abandoned", "releasing", "released", "stopped"):
        return _skip(f"custody:{custody}")
    hcode = _head_code(row)
    if hcode is not None:
        return _skip(f"head_code:{hcode}")
    live_state = _effective_liveness(row)
    if live_state != "exited":
        return _skip("process_not_exited")
    use_resume = bool(_session(row))
    orig_task = ""
    orig_prompt_path = ap.get("orig_prompt_file") or sa.get("prompt_file")
    if not use_resume:
        if not allow_restart:
            return _skip("missing_session")
        try:
            cwd_val = sa.get("cwd")
            wt_val = row.get("worktree")
            if not cwd_val or not wt_val or not Path(cwd_val).samefile(wt_val):
                return _skip("cwd_mismatch")
        except (TypeError, OSError, ValueError):
            return _skip("cwd_unreadable")
        try:
            pfile = Path(orig_prompt_path)
            orig_task = (pfile.read_text(encoding="utf-8")
                         if pfile.is_file() and not pfile.is_symlink() else "")
        except (KeyError, TypeError, OSError, ValueError):
            orig_task = ""
        if not orig_task.strip():
            return _skip("missing_prompt_file")
    n = int(attempt_count if attempt_count is not None else (ap.get("auto_continue_attempts") or 0))
    if n >= max_attempts:
        if track_attempts:
            ap["auto_continue_stopped"] = "max_attempts"
        _log(sr, "auto_continue_exhausted", run_id=row["run_id"], reason=reason, attempts=n, max_attempts=max_attempts)
        return _skip("max_retries_exhausted")
    entries = brought_entries if brought_entries is not None else _repo_entries(row, ap)
    head_sha = _auto_continue_head_sha(row, ap, entries)
    payload_obj = outcome.get("left") if reason == "left" else (findings or detail)
    payload_text = json.dumps(payload_obj, ensure_ascii=False, sort_keys=True)
    fp = hashlib.sha256(f"{reason}|{head_sha}|{payload_text}".encode("utf-8")).hexdigest()[:16]
    history = list(ap.get("auto_continue_history") or [])
    if history and isinstance(history[-1], dict) and history[-1].get("fingerprint") == fp:
        ap["auto_continue_stopped"] = "loop_detected"
        _log(sr, "auto_continue_loop_detected", run_id=row["run_id"], reason=reason, head=head_sha, fingerprint=fp)
        return _skip("loop_detected")
    next_attempt = attempt_override if attempt_override is not None else (n + 1)
    next_sa = copy.deepcopy(sa)
    next_ap = _ap(next_sa)
    if ap_updates:
        next_ap.update(ap_updates)
    prompt_body = (
        prompt_override
        if prompt_override is not None
        else _auto_continue_prompt(
            reason, next_attempt, max_attempts, outcome, detail, findings, review_path=review_path,
        )
    )
    if use_resume:
        full_prompt = _resume_text(next_ap, prompt_body)
        eff_resume_reason = resume_reason
    else:
        full_prompt = _resume_text(next_ap, RESUME_PREAMBLE, orig_task, prompt_body)
        eff_resume_reason = "restart"
    prompt_tag = (
        f"{row['run_id']}-aa{next_attempt}"
        if resume_reason == "auto_accept_continue"
        else f"{row['run_id']}-autocont{next_attempt}"
    )
    prompt_path = _prompt_file(sr, prompt_tag, full_prompt)
    if track_attempts:
        next_ap["auto_continue_attempts"] = n + 1
    if not use_resume and orig_prompt_path:
        next_ap["orig_prompt_file"] = str(orig_prompt_path)
    next_ap["auto_continue_history"] = [
        *history[-19:],
        {"attempt": next_attempt, "reason": reason, "fingerprint": fp, "head": head_sha,
         "at": _iso(now or _utcnow())},
    ]
    next_ap["resume"] = {
        "prompt_file": prompt_path,
        "reason": eff_resume_reason,
        **({"auto_continue": True} if not use_resume else {}),
    }
    next_ap.pop("processed", None)
    next_ap.pop("denials_gate_raised", None)
    next_ap.pop("accepted", None)
    next_ap.pop("pre_review", None)
    next_ap.pop("review", None)
    next_ap.pop("reviews", None)
    next_ap.pop("safety_paths", None)
    next_ap.pop("hold_messages", None)
    next_ap.pop("auto_continue_stopped", None)
    next_ap.pop("auto_continue_blocked_reason", None)
    next_ap.pop("auto_continue_not_resumable", None)
    if not store.transition(row["run_id"], ["ready"], "queued", error_code=None, error_detail=None,
                            wait_reason=None, resume_after=None, start_args=next_sa,
                            exclude_custody=("abandoned", "releasing", "released", "stopped")):
        return "transition_failed"
    wake.drop(sr, f"auto-continue-{row['run_id']}")
    _log(sr, "auto_continue", run_id=row["run_id"], reason=reason, attempt=next_attempt,
         max_attempts=max_attempts, head=head_sha)
    out.setdefault("auto_continued", []).append({
        "run_id": row["run_id"], "reason": reason, "attempt": next_attempt, "max_attempts": max_attempts,
    })
    return "continued"


def _auto_accept_policy(target: dict) -> dict:
    """Resolve the per-repo `auto_accept` policy for a changed target repo (default: disabled)."""
    try:
        return delivery_config.resolve_repo_auto_accept(target["repo"], name=target.get("name"))
    except Exception:  # noqa: BLE001 - malformed config falls back to disabled (human H4)
        return copy.deepcopy(delivery_config.AUTO_ACCEPT_DEFAULTS)


def _auto_accept_policy_many(changed: list[dict]) -> dict:
    """Resolve `auto_accept` across one or more changed repos.

    When multiple repos changed, auto-accept is enabled only if every repo enables it,
    using the most conservative retry budgets."""
    if not changed:
        return copy.deepcopy(delivery_config.AUTO_ACCEPT_DEFAULTS)
    policies = [_auto_accept_policy(t) for t in changed]
    if len(policies) == 1:
        return policies[0]
    if not all(p.get("enabled") for p in policies):
        return copy.deepcopy(delivery_config.AUTO_ACCEPT_DEFAULTS)
    return {
        "enabled": True,
        "max_retries": min(int(p.get("max_retries") or 0) for p in policies),
        "rebase_retries": min(int(p.get("rebase_retries") or 0) for p in policies),
        "fetch_retries": min(int(p.get("fetch_retries") or 0) for p in policies),
        "retry_backoff_seconds": max(int(p.get("retry_backoff_seconds") or 0) for p in policies),
        "max_backoff_seconds": max(int(p.get("max_backoff_seconds") or 0) for p in policies),
        "continue_on": sorted(set.intersection(*(set(p.get("continue_on") or ()) for p in policies))),
        "rebase_on": sorted(set.intersection(*(set(p.get("rebase_on") or ()) for p in policies))),
        "backoff_on": sorted(set.intersection(*(set(p.get("backoff_on") or ()) for p in policies))),
    }


_AUTO_ACCEPT_ENV_TRANSIENT_CODES = frozenset({
    "main_dirty",
    "main_not_synced",
    "fetch_failed",
})
_H4_BACKOFF_RETRY_CODES = frozenset(delivery_config.AUTO_ACCEPT_DEFAULTS["backoff_on"]) | {
    "main_dirty",
    "main_not_synced",
}
_H4_SYNC_REBASE_CODES = frozenset(delivery_config.AUTO_ACCEPT_DEFAULTS["rebase_on"])
_H4_CONTINUE_CODES = frozenset(delivery_config.AUTO_ACCEPT_DEFAULTS["continue_on"]) | {
    "rebase_conflict",
    "check_timeout",
}
_H4_RECOVERABLE_CODES = _H4_BACKOFF_RETRY_CODES | _H4_SYNC_REBASE_CODES | _H4_CONTINUE_CODES

_AUTO_ACCEPT_NON_RETRYABLE = frozenset({
    "main_not_checked_out",
})

_AUTO_ACCEPT_LEGACY_ENV_REASONS = frozenset({
    "main_dirty",
    "main_not_synced",
    "fetch_failed",
    "non_retryable:main_dirty",
    "non_retryable:main_not_synced",
    "fetch_retries_exhausted",
})


def _probe_repo_env_health(
    sr: Path,
    repo: str | Path | None,
    base_branch: str | None = None,
    *,
    repo_name: str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Read-only probe of repository environment health for generation-based latch evaluation."""
    if not repo:
        return {
            "main_clean": False,
            "main_synced": False,
            "fetch_ok": False,
            "checked_out_branch": "",
            "target_sha": "",
            "status": "unavailable",
        }
    repo_path = Path(repo)
    if not repo_path.is_dir():
        return {
            "main_clean": False,
            "main_synced": False,
            "fetch_ok": False,
            "checked_out_branch": "",
            "target_sha": "",
            "status": "unavailable",
        }
    check_now = now or _utcnow()
    fetch_ok = True
    for key in (f"fetch:{repo_name}" if repo_name else "", f"fetch:{repo_path}", f"fetch:{repo_path.name}"):
        if key and env_health.blocked(sr, key, check_now) is not None:
            fetch_ok = False
            break
    main_clean = True
    main_synced = True
    checked_out = ""
    target_sha = ""
    if (repo_path / ".git").exists():
        st = _git_cmd(repo_path, "status", "--porcelain")
        main_clean = st is not None and st.returncode == 0 and not st.stdout.strip()
        br = _git_cmd(repo_path, "symbolic-ref", "--short", "-q", "HEAD")
        checked_out = br.stdout.strip() if (br is not None and br.returncode == 0) else ""
        target_br = str(base_branch or checked_out or "main").strip()
        if target_br:
            loc = _git_cmd(repo_path, "rev-parse", "--verify", f"refs/heads/{target_br}")
            local_sha = loc.stdout.strip() if (loc is not None and loc.returncode == 0) else ""
            rem = _git_cmd(repo_path, "rev-parse", "--verify", f"refs/remotes/origin/{target_br}")
            remote_sha = rem.stdout.strip() if (rem is not None and rem.returncode == 0) else ""
            target_sha = local_sha or remote_sha
            if local_sha and remote_sha and local_sha != remote_sha:
                main_synced = False
    issues: list[str] = []
    if not main_clean:
        issues.append("main_dirty")
    if not main_synced:
        issues.append("main_not_synced")
    if not fetch_ok:
        issues.append("fetch_failed")
    return {
        "main_clean": main_clean,
        "main_synced": main_synced,
        "fetch_ok": fetch_ok,
        "checked_out_branch": checked_out,
        "target_sha": target_sha,
        "status": "ok" if not issues else ",".join(issues),
    }


def _git_cmd(repo: Path, *args: str, timeout: int = 10) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _probe_targets_env_health(
    sr: Path,
    targets: list[dict] | None,
    *,
    now: dt.datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Build `{repo_key: env_health}` across all targets (read-only)."""
    out: dict[str, dict[str, Any]] = {}
    for t in targets or ():
        if not isinstance(t, dict):
            continue
        repo_str = str(t.get("repo") or t.get("name") or "")
        if not repo_str or repo_str in out:
            continue
        out[repo_str] = _probe_repo_env_health(
            sr,
            t.get("repo"),
            base_branch=t.get("base_branch"),
            repo_name=t.get("name"),
            now=now,
        )
    return out


def _latest_h4_answer_id(sr: Path, run_id: str | None) -> str:
    """Return the latest closed/answered H4 item ID for a run, or empty string."""
    if not run_id:
        return ""
    try:
        matched = [
            i for i in hitl.list_items(sr, include_notices=False)
            if i.get("gate") == "H4"
            and (i.get("origin") or {}).get("run_id") == run_id
            and (i.get("status") == "closed" or i.get("answer") is not None)
        ]
    except Exception:  # noqa: BLE001
        return ""
    if not matched:
        return ""
    latest = max(
        matched,
        key=lambda i: (
            str(i.get("answered_at") or i.get("closed_at") or i.get("updated_at") or i.get("created_at") or ""),
            str(i.get("id") or ""),
        ),
    )
    return str(latest.get("id") or "")


def _delivery_generation(
    targets: list[dict] | None,
    *,
    h4_answer_id: str | None = None,
    env_health_map: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Compute a deterministic optimistic-lock generation token (D-a7075474 / WI-cd882558).

    Keyed on `(repo, source_sha, target_sha, h4_answer_id, env_health)` across sorted targets so
    the same generation never re-disturbs, while environment recovery or external fact changes
    change the generation and automatically break stale escalation latches.
    """
    ans_id = str(h4_answer_id or "")
    tuples: list[tuple[str, str, str, str, str]] = []
    for t in targets or ():
        if not isinstance(t, dict):
            continue
        repo_str = str(t.get("repo") or t.get("name") or "")
        branch = str(t.get("branch") or "")
        source_sha = str(t.get("source_sha") or _branch_head_sha(t.get("repo"), branch) or "")
        env_info = (env_health_map or {}).get(repo_str) or {}
        target_sha = str(t.get("target_sha") or env_info.get("target_sha") or t.get("base") or "")
        env_status = str(env_info.get("status") or "unknown")
        tuples.append((repo_str, source_sha, target_sha, ans_id, env_status))
    tuples.sort()
    payload = json.dumps(tuples, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_env_transient_escalation(reason: str | None) -> bool:
    if not isinstance(reason, str):
        return False
    r = reason.strip()
    return (
        r in _AUTO_ACCEPT_LEGACY_ENV_REASONS
        or r.startswith("env_blocked:")
        or r.startswith("env_transient:")
    )


def _is_non_breakable_escalation(reason: str | None) -> bool:
    if not isinstance(reason, str):
        return False
    r = reason.strip()
    return (
        r.startswith("hard_gate:")
        or r == "post_merge_sha"
        or r.startswith("outcome_asks:")
        or r.startswith("non_retryable:")
    ) and r not in ("non_retryable:main_dirty", "non_retryable:main_not_synced")


def _should_break_escalation_latch(
    ap: dict,
    *,
    current_generation: str,
    env_health_map: dict[str, dict[str, Any]],
) -> tuple[bool, str | None]:
    """Decide whether an `auto_accept.escalated_reason` latch should break for re-evaluation.

    Returns `(should_break, reason)` where `reason` is `"env_recovered"`, `"generation_changed"`,
    or `None`. Never breaks hard-gate, post-merge, outcome-asks, or `main_not_checked_out` latches.
    Legacy latches without `escalated_generation` are only broken for env-transient reasons once
    the environment recovers (preserving D-a7075474 Q3 against reviving old non-env branches).
    """
    aa = ap.get("auto_accept")
    if not isinstance(aa, dict):
        return False, None
    esc_reason = aa.get("escalated_reason")
    if not esc_reason:
        return False, None
    if _is_non_breakable_escalation(esc_reason):
        return False, None
    esc_gen = str(aa.get("escalated_generation") or "")
    all_env_ok = bool(env_health_map) and all(
        str(v.get("status") or "") == "ok" for v in env_health_map.values()
    )
    last_code = str(aa.get("last_code") or "")
    is_env_esc = _is_env_transient_escalation(esc_reason) and (
        not last_code or last_code in _AUTO_ACCEPT_ENV_TRANSIENT_CODES
    )
    if is_env_esc:
        if all_env_ok:
            return True, "env_recovered"
        return False, None
    if esc_gen and current_generation and current_generation != esc_gen:
        return True, "generation_changed"
    return False, None


def _clear_escalation_latch(ap: dict) -> None:
    """Clear stale latch fields from `start_args.autopilot.auto_accept`."""
    aa = ap.get("auto_accept")
    if not isinstance(aa, dict):
        return
    for key in (
        "escalated_reason",
        "env_block_code",
        "escalated_generation",
        "escalated_env_health",
        "next_retry_at",
        "fetch_attempts",
    ):
        aa.pop(key, None)


def _recoverable_h4_policy(code: str) -> dict:
    """Fallback retry policy for internal recoverable H4 errors even without explicit auto_accept."""
    base = copy.deepcopy(delivery_config.AUTO_ACCEPT_DEFAULTS)
    base["enabled"] = True
    base["continue_on"] = sorted(_H4_CONTINUE_CODES)
    base["rebase_on"] = sorted(_H4_SYNC_REBASE_CODES)
    base["backoff_on"] = sorted(_H4_BACKOFF_RETRY_CODES)
    if code in _H4_BACKOFF_RETRY_CODES or code in _AUTO_ACCEPT_ENV_TRANSIENT_CODES:
        base["fetch_retries"] = max(int(base.get("fetch_retries") or 0), 3)
    return base


def _auto_accept_recovery(
    policy: dict,
    aa_state: dict,
    failure: dict | None,
    outcome: dict | None,
    now: dt.datetime,
) -> tuple[str, dict]:
    """Decide how to recover from a failed auto-accept check/review/apply.

    Returns `(action, info)` where `action` is one of:
    - `"retry_backoff"`: transient error (e.g. `fetch_failed`, `main_dirty`, `main_not_synced`),
      defer until exponential backoff expires
    - `"env_wait"`: environment transient retry budget exhausted; latch with generation and route to
      `ops_recovery` (no human H4 per D-9b711ba7) until environment recovers or facts change
    - `"retry_rebase"`: `main_moved`, retry rebase + check + review on the next tick
    - `"continue_run"`: recoverable failure (e.g. `check_failed`, `review_must_fix`), resume run with feedback
    - `"hitl"`: hard gate or non-env retry budget exhausted; escalate to H4
    """
    if not failure or failure.get("ok") is True:
        return "hitl", {"reason": "no_failure"}
    if failure.get("sha"):
        return "hitl", {"reason": "post_merge_sha"}
    asks = run_outcome.asks(outcome) if outcome else None
    if asks:
        return "hitl", {"reason": f"outcome_asks:{asks}"}
    code = str(failure.get("code") or "")
    if code in failure_triage.HARD_GATE_ERROR_CODES:
        return "hitl", {"reason": f"hard_gate:{code}"}
    if code in _AUTO_ACCEPT_NON_RETRYABLE:
        return "hitl", {"reason": f"non_retryable:{code}"}
    if code in _AUTO_ACCEPT_ENV_TRANSIENT_CODES:
        used = int(aa_state.get("fetch_attempts") or 0)
        limit = int(policy.get("fetch_retries") or 0)
        if used < limit:
            base = int(policy.get("retry_backoff_seconds") or 0)
            cap = int(policy.get("max_backoff_seconds") or base)
            delay = min(cap, base * (2 ** used))
            next_at = _iso(now + dt.timedelta(seconds=delay))
            aa_state["fetch_attempts"] = used + 1
            aa_state["next_retry_at"] = next_at
            aa_state["last_code"] = code
            return "retry_backoff", {
                "attempt": used + 1,
                "limit": limit,
                "delay_seconds": delay,
                "next_retry_at": next_at,
                "env_transient": True,
            }
        aa_state["last_code"] = code
        return "env_wait", {"reason": f"env_blocked:{code}", "code": code, "env_transient": True}
    if code in (policy.get("backoff_on") or ()):
        used = int(aa_state.get("fetch_attempts") or 0)
        limit = int(policy.get("fetch_retries") or 0)
        if used < limit:
            base = int(policy.get("retry_backoff_seconds") or 0)
            cap = int(policy.get("max_backoff_seconds") or base)
            delay = min(cap, base * (2 ** used))
            next_at = _iso(now + dt.timedelta(seconds=delay))
            aa_state["fetch_attempts"] = used + 1
            aa_state["next_retry_at"] = next_at
            aa_state["last_code"] = code
            return "retry_backoff", {
                "attempt": used + 1,
                "limit": limit,
                "delay_seconds": delay,
                "next_retry_at": next_at,
            }
        aa_state["last_code"] = code
        return "hitl", {"reason": "fetch_retries_exhausted"}
    if code in (policy.get("rebase_on") or ()):
        used = int(aa_state.get("rebase_attempts") or 0)
        limit = int(policy.get("rebase_retries") or 0)
        if used < limit:
            aa_state["rebase_attempts"] = used + 1
            aa_state["last_code"] = code
            return "retry_rebase", {"attempt": used + 1, "limit": limit}
        aa_state["last_code"] = code
        return "hitl", {"reason": "rebase_retries_exhausted"}
    if code in (policy.get("continue_on") or ()):
        used = int(aa_state.get("continue_attempts") or 0)
        limit = int(policy.get("max_retries") or 0)
        if used < limit:
            aa_state["continue_attempts"] = used + 1
            aa_state["last_code"] = code
            return "continue_run", {"attempt": used + 1, "limit": limit}
        aa_state["last_code"] = code
        return "hitl", {"reason": "max_retries_exhausted"}
    aa_state["last_code"] = code
    return "hitl", {"reason": f"non_recoverable:{code}"}


def _auto_accept_continue_prompt(failure: dict, attempt: int, limit: int, *, findings: str = "") -> str:
    """Build the continuation prompt injected when auto-accept resumes a run after check/review/rebase failure."""
    code = str(failure.get("code") or "failed")
    detail = hitl.redact(str(failure.get("detail") or "").strip(), AUTO_CONTINUE_MAX_DETAIL)
    if code == "rebase_conflict":
        lines = [
            f"Auto-accept verification stopped with `rebase_conflict` (attempt {attempt}/{limit}).",
            "The latest base branch has already been fetched into this remoteless worktree as `refs/loome/rebase-base`.",
            "Run `git rebase refs/loome/rebase-base` directly inside this worktree (do NOT run `git fetch`, "
            "do NOT add git remotes, and do NOT create `refs/remotes/*`), "
            "resolve all merge conflicts preserving both sides' intent, re-run the affected tests to verify, "
            "and commit cleanly.",
        ]
        base_sha = str(failure.get("base_sha") or "").strip()
        rebase_commit = str(failure.get("rebase_commit") or "").strip()
        conflicted = failure.get("conflicted_files")
        if base_sha:
            lines.append(f"Base SHA: {base_sha}")
        if rebase_commit:
            lines.append(f"Rebase commit: {rebase_commit}")
        if isinstance(conflicted, (list, tuple)) and conflicted:
            lines.append("Conflicted files:")
            lines.extend(f"- {str(f).strip()}" for f in conflicted if str(f).strip())
        elif isinstance(conflicted, str) and conflicted.strip():
            lines.append(f"Conflicted files: {conflicted.strip()}")
    elif code == "check_timeout" or (code == "check_failed" and "TimeoutExpired" in detail):
        lines = [
            f"Auto-accept verification stopped with `{code}` timeout (attempt {attempt}/{limit}).",
            "Diagnose WHY the check timed out (e.g., slow, hanging, or inappropriate test cases, missing test "
            "mapping in `dev/loome-project.json`, excessive test scope, or genuine timeout threshold). Remediate "
            "the root cause (fix hangs, optimize or trim inappropriate slow tests, fix mappings, or adjust timeout "
            "config as appropriate), re-run the affected tests to verify they pass, commit locally "
            "(do NOT amend or rebase earlier commits), and finish cleanly.",
        ]
    elif code == "check_failed":
        lines = [
            f"Auto-accept verification stopped with `check_failed` (attempt {attempt}/{limit}).",
            "Diagnose WHY the check failed (e.g., failing tests, missing/broken test mapping in "
            "`dev/loome-project.json`, or regression introduced on this branch), remediate the root cause, "
            "re-run the affected tests to verify they pass, commit locally "
            "(do NOT amend or rebase earlier commits), and finish cleanly.",
        ]
    else:
        lines = [
            f"Auto-accept verification stopped with `{code}` (attempt {attempt}/{limit}).",
            "Fix every reported issue on this branch, re-run the relevant tests, commit locally "
            "(do NOT amend or rebase earlier commits), and finish cleanly.",
        ]
    lines.append(
        "Rules stay the same: do not push, merge, deploy, or send anything outside this worktree."
    )
    if findings:
        lines.extend(["", "Review findings:", findings])
    elif detail:
        lines.extend(["", "Failure detail:", detail])
    review_path = failure.get("review")
    if review_path:
        lines.extend(["", f"Review record: {review_path}"])
    return "\n".join(lines)


def _prepare_rebase_base_ref(
    clone: str | Path,
    repo: str | Path,
    *,
    base_sha: str = "",
    base_branch: str = "",
) -> str | None:
    """Fetch the target repo's base ref into `refs/loome/rebase-base` inside a remoteless clone.

    Returns `None` on success, or an error reason string if fetching failed or created `refs/remotes/*`.
    """
    if not (clone and repo and Path(clone).is_dir() and Path(repo).is_dir()):
        return "rebase_base_missing_target"
    eff_branch = (base_branch or "").strip()
    if not eff_branch:
        sym = _git(repo, "symbolic-ref", "--short", "HEAD")
        if sym is not None and sym.returncode == 0 and sym.stdout.strip():
            eff_branch = sym.stdout.strip()
        else:
            eff_branch = "main"
    before_remotes_res = _git(clone, "for-each-ref", "--format=%(refname)", "refs/remotes")
    before_remotes = before_remotes_res.stdout.strip() if before_remotes_res and before_remotes_res.returncode == 0 else ""
    refspecs: list[str] = []
    sha_clean = (base_sha or "").strip()
    if sha_clean and re.fullmatch(r"[0-9a-fA-F]{7,64}", sha_clean):
        refspecs.append(f"+{sha_clean}:refs/loome/rebase-base")
    refspecs.append(f"+refs/heads/{eff_branch}:refs/loome/rebase-base")
    fetched = False
    for refspec in refspecs:
        got = _git(
            clone,
            "fetch",
            "--quiet",
            "--no-tags",
            "--no-recurse-submodules",
            str(repo),
            refspec,
            timeout=120,
        )
        if got is not None and got.returncode == 0:
            fetched = True
            break
    if not fetched:
        return "rebase_base_fetch_failed"
    check_ref = _git(clone, "rev-parse", "--verify", "-q", "refs/loome/rebase-base")
    if check_ref is None or check_ref.returncode != 0:
        return "rebase_base_fetch_failed"
    remotes = _git(clone, "for-each-ref", "--format=%(refname)", "refs/remotes")
    if remotes is None or remotes.returncode != 0 or remotes.stdout.strip() != before_remotes:
        return "rebase_base_created_remotes"
    return None


def _settle_self_apply_result(
    sr: Path,
    store: RunStore,
    items: _Items,
    row: dict,
    sa: dict,
    ap: dict,
    cfg: dict | None,
    out: dict,
    now: dt.datetime | None,
    on_completed: Callable[[str, str, dict], Any] | None,
    target: dict,
    changed: list[dict],
    applied: dict | None,
    accepted: dict | None,
    opened: list[str],
    gate_raised: bool,
    ac_stopped_now: bool = False,
) -> bool:
    """Apply review/safety/auto-accept/auto-continue/clone-cleanup/H4 settlement for a finished run.

    Returns True when auto-accept recovery or `_maybe_auto_continue` already transitioned/deferred
    the row (caller should continue).
    """
    for res in (applied, accepted):
        if res and res.get("review"):  # the kept verdict, relative to the state root
            ap["review"] = res["review"]
        if res and res.get("reviews"):
            ap["reviews"] = res["reviews"]
    review_info = _review_info_from_result(
        accepted if accepted is not None else applied,
        is_applied=accepted is None and applied is not None,
    )
    if isinstance(accepted, dict) and accepted.get("pre_review") and review_info is not None:
        ap["pre_review"] = review_info
    if changed:
        ap["brought_back_entries"] = [
            {
                "name": e.get("name"),
                "repo": str(e["repo"]),
                "branch": e.get("branch") or row.get("branch"),
                "base": e.get("base") or ap.get("base"),
                "base_branch": e.get("base_branch") or ap.get("base_branch"),
            }
            for e in changed
            if isinstance(e, dict) and e.get("repo")
        ]
    ap.pop("safety_paths", None)
    if applied and applied.get("sha") and applied.get("safety_paths"):  # merged; `status` shows them
        ap["safety_paths"] = applied["safety_paths"]
    cur_now = now or _utcnow()
    aa_policy = _auto_accept_policy_many(changed)
    is_applied_failure = applied is not None and not applied.get("ok")
    is_accepted_failure = isinstance(accepted, dict) and not accepted.get("ok")
    is_accepted_infra_failure = (
        is_accepted_failure
        and str(accepted.get("code") or "") in (_H4_BACKOFF_RETRY_CODES | _H4_SYNC_REBASE_CODES)
    )
    failure_res = (
        applied if is_applied_failure
        else (accepted if (is_accepted_failure if aa_policy.get("enabled") else is_accepted_infra_failure) else None)
    )
    raw_failure_res = (
        applied if is_applied_failure
        else (accepted if is_accepted_failure else None)
    )
    failure_code = str(raw_failure_res.get("code") or "") if raw_failure_res else ""
    if (not aa_policy.get("enabled")
            and failure_res is not None
            and failure_code in _H4_RECOVERABLE_CODES
            and failure_code not in (AUTO_CONTINUE_SELF_APPLY_CODES | AUTO_CONTINUE_ACCEPT_CODES)
            and not failure_res.get("sha")):
        # Internal review/sync/conflict errors never land on human H4 before automatic retries are exhausted.
        # (`check_failed`/`review_must_fix` fall through to `_maybe_auto_continue` when `auto_accept` is off.)
        aa_policy = _recoverable_h4_policy(failure_code)
    aa_enabled = bool(aa_policy.get("enabled"))
    aa_state = dict(ap.get("auto_accept") or {}) if aa_enabled else {}
    if aa_enabled:
        aa_state.pop("next_retry_at", None)
        aa_state.pop("escalated_reason", None)
        if isinstance(ap.get("auto_accept"), dict):
            ap["auto_accept"].pop("next_retry_at", None)
            ap["auto_accept"].pop("escalated_reason", None)
    else:
        ap.pop("auto_accept", None)
    if not ac_stopped_now and aa_enabled and failure_res is not None:
        env_health_map = _probe_targets_env_health(sr, changed, now=cur_now)
        current_gen = _delivery_generation(
            changed,
            h4_answer_id=_latest_h4_answer_id(sr, row.get("run_id")),
            env_health_map=env_health_map,
        )
        env_health_summary = {k: str(v.get("status") or "unknown") for k, v in env_health_map.items()}
        aa_candidate = dict(aa_state)
        prior_continue_attempts = int(aa_state.get("continue_attempts") or 0)
        action, aa_info = _auto_accept_recovery(
            aa_policy, aa_candidate, failure_res, ap.get("outcome"), cur_now,
        )
        if action == "env_wait":
            env_code = str(aa_info.get("code") or failure_res.get("code") or "env_blocked")
            aa_candidate["escalated_reason"] = aa_info.get("reason") or f"env_blocked:{env_code}"
            aa_candidate["env_block_code"] = env_code
            aa_candidate["escalated_generation"] = current_gen
            aa_candidate["escalated_env_health"] = env_health_summary
            ap["auto_accept"] = aa_candidate
            ap["processed"] = "ready"
            ap["phase"] = "settled"
            ap["items"] = [*ap.get("items", []), *opened]
            ap["denials_gate_raised"] = gate_raised
            try:
                hitl.record_ops_recovery(
                    sr,
                    code=env_code,
                    title=f"Environment blocked auto-accept ({env_code}) for {row.get('work_item_ref') or row['run_id']}",
                    detail=str(failure_res.get("detail") or ""),
                    source="auto_accept_env",
                    action="env_wait",
                    work_item_id=row.get("work_item_ref"),
                    run_id=row["run_id"],
                    meta={"generation": current_gen},
                    now=cur_now,
                )
            except Exception:  # noqa: BLE001 - best-effort ops channel never blocks tick
                pass
            out.setdefault("env_blocked", []).append({
                "run_id": row["run_id"],
                "code": env_code,
                "generation": current_gen,
            })
            store.set_fields_if_custody_not(
                row["run_id"], "ready", ("abandoned", "releasing", "released", "stopped"), start_args=sa,
            )
            return True
        if action in ("retry_backoff", "retry_rebase"):
            heal_failed: dict | None = None
            if failure_res.get("code") == "main_not_synced" and target.get("repo"):
                heal = _auto_heal_main_not_synced(target["repo"], sr=sr)
                if not heal.get("ok") and heal.get("code") != "fetch_failed":
                    heal_failed = heal
            if heal_failed is not None:
                aa_candidate.pop("next_retry_at", None)
                aa_candidate["escalated_reason"] = f"main_sync_failed:{heal_failed.get('code') or 'error'}"
                aa_candidate["escalated_generation"] = current_gen
                aa_candidate["escalated_env_health"] = env_health_summary
                aa_candidate["last_generation"] = current_gen
                ap["auto_accept"] = aa_candidate
            else:
                aa_candidate["last_generation"] = current_gen
                ap["auto_accept"] = aa_candidate
                ap.pop("processed", None)
                ap["items"] = [*ap.get("items", []), *opened]
                ap["denials_gate_raised"] = gate_raised
                out.setdefault("auto_accept_retries", []).append({
                    "run_id": row["run_id"],
                    "action": action,
                    "code": failure_res.get("code"),
                    **aa_info,
                })
                store.set_fields_if_custody_not(
                    row["run_id"], "ready", ("abandoned", "releasing", "released", "stopped"), start_args=sa,
                )
                return True
        elif action == "continue_run":
            aa_code = str(failure_res.get("code") or "failed")
            rebase_prep_error: str | None = None
            if aa_code == "rebase_conflict":
                target_repo_hint = str(failure_res.get("repo") or "").strip()
                rebase_targets = [
                    e for e in changed
                    if isinstance(e, dict) and e.get("repo") and e.get("clone")
                ]
                if target_repo_hint and len(rebase_targets) > 1:
                    matched = [
                        e for e in rebase_targets
                        if str(e.get("repo")) == target_repo_hint or str(e.get("name")) == target_repo_hint
                    ]
                    if matched:
                        rebase_targets = matched
                if not rebase_targets and target.get("repo") and target.get("clone"):
                    rebase_targets = [target]
                if not rebase_targets:
                    rebase_prep_error = "rebase_base_missing_target"
                else:
                    for rt in rebase_targets:
                        rebase_prep_error = _prepare_rebase_base_ref(
                            rt["clone"],
                            rt["repo"],
                            base_sha=str(failure_res.get("base_sha") or "").strip(),
                            base_branch=str(
                                rt.get("base_branch") or target.get("base_branch") or ap.get("base_branch") or ""
                            ).strip(),
                        )
                        if rebase_prep_error is not None:
                            break
            if rebase_prep_error is not None:
                aa_state["last_code"] = aa_code
                aa_state["escalated_reason"] = rebase_prep_error
                aa_state["escalated_generation"] = current_gen
                aa_state["escalated_env_health"] = env_health_summary
                ap["auto_accept"] = aa_state
                ac_res = "not_continued"
                skip_reasons = [rebase_prep_error]
            else:
                aa_findings = (
                    _read_review_must_fix(sr, failure_res.get("review"))
                    if aa_code == "review_must_fix" else ""
                )
                guidance = _auto_accept_continue_prompt(
                    failure_res, aa_info["attempt"], aa_info["limit"],
                    findings=aa_findings,
                )
                skip_reasons = []
                ac_res = _maybe_auto_continue(
                    sr, store, row, sa, ap, cfg, out, cur_now,
                    reason=aa_code,
                    detail=str(failure_res.get("detail") or ""),
                    findings=aa_findings,
                    brought_entries=changed,
                    gate_raised=gate_raised,
                    max_attempts_override=int(aa_policy.get("max_retries") or 0),
                    attempt_count=prior_continue_attempts,
                    attempt_override=aa_info["attempt"],
                    track_attempts=False,
                    prompt_override=guidance,
                    allow_restart=True,
                    resume_reason="auto_accept_continue",
                    review_path=failure_res.get("review"),
                    ap_updates={"auto_accept": aa_candidate, "last_continue_reason": aa_code},
                    skip_reason_out=skip_reasons,
                )
            if ac_res == "continued":
                out.setdefault("auto_accept_retries", []).append({
                    "run_id": row["run_id"],
                    "action": action,
                    "code": aa_code,
                    **aa_info,
                })
                return True
            if ac_res == "transition_failed":
                return True
            blocked_reason = (
                ap.pop("auto_continue_blocked_reason", None)
                or (skip_reasons[0] if skip_reasons else "auto_continue_blocked")
            )
            aa_state["last_code"] = aa_code
            aa_state["escalated_reason"] = blocked_reason
            aa_state["escalated_generation"] = current_gen
            aa_state["escalated_env_health"] = env_health_summary
            ap["auto_accept"] = aa_state
        else:
            # Non-recoverable, hard gate, or retries exhausted -> fall through to H4
            aa_candidate["escalated_reason"] = aa_info.get("reason") or "auto_accept_escalated"
            aa_candidate["escalated_generation"] = current_gen
            aa_candidate["escalated_env_health"] = env_health_summary
            ap["auto_accept"] = aa_candidate
    elif (not ac_stopped_now and applied is not None and not applied.get("ok") and not applied.get("sha")
          and applied.get("code") in AUTO_CONTINUE_SELF_APPLY_CODES):
        ac_reason = applied["code"]
        ac_findings = (_read_review_must_fix(sr, applied.get("review"))
                       if ac_reason == "review_must_fix" else "")
        ac_res = _maybe_auto_continue(
            sr, store, row, sa, ap, cfg, out, now,
            reason=ac_reason, detail=applied.get("detail") or "",
            findings=ac_findings, brought_entries=changed, gate_raised=gate_raised,
        )
        if ac_res in ("continued", "transition_failed"):
            return True
        if not ap.get("auto_continue_stopped"):
            ap["auto_continue_not_resumable"] = True
    elif (not ac_stopped_now and accepted is not None and not accepted.get("ok")
          and accepted.get("code") in AUTO_CONTINUE_ACCEPT_CODES):
        ac_findings = _read_review_must_fix(sr, accepted.get("review"))
        ac_res = _maybe_auto_continue(
            sr, store, row, sa, ap, cfg, out, now,
            reason="accept_review_must_fix", detail=accepted.get("detail") or "",
            findings=ac_findings, brought_entries=changed, gate_raised=gate_raised,
        )
        if ac_res in ("continued", "transition_failed"):
            return True
        if not ap.get("auto_continue_stopped"):
            ap["auto_continue_not_resumable"] = True
    folder = None
    if _inside(sr, row.get("worktree")):  # uncommitted leftovers are saved first (D-0795a2fe)
        brought = {e["clone"] for e in changed if e.get("clone")}
        if _remove_clone(sr, row, ap, out, lambda: None, brought_back=brought):  # row is written below
            ap["cleaned"] = True
            if ap["save"].get("state") == "saved":
                if ap["save"].get("repos"):
                    refs_desc = ", ".join(
                        f"{s.get('name') or s.get('repo')}:{s['ref']}" for s in ap["save"]["repos"]
                    )
                    folder = (f"its uncommitted work was saved ({refs_desc}) "
                              "and the run directory was removed.")
                else:
                    folder = (f"its uncommitted work was saved as {ap['save']['ref']} "
                              "and the run directory was removed.")
        else:
            folder = f"the run directory was kept ({ap['save']['reason']})."
    if applied is not None and applied.get("ok"):
        ap["applied"] = applied["sha"]
        notes = {k: applied[k] for k in ("host_settings_kept", "doctor_problems") if applied.get(k)}
        if notes:  # what the install left alone in the host's settings
            ap["install"] = notes
        if applied.get("safety_paths"):
            notes = {**notes, "safety_paths": applied["safety_paths"]}
        out["applied"].append({"run_id": row["run_id"], "sha": applied["sha"], **notes})
        _resolve_ops_recovery_for_run(
            sr, run_id=row["run_id"], work_item_id=row.get("work_item_ref"), reason="applied", now=cur_now,
        )
        if on_completed is not None:
            vshots = _ingest_outcome_screenshots(sr, row, ap, out)
            try:
                on_completed(ap["item"]["id"], "work_item.merged", {
                    "run_id": row["run_id"],
                    "repo": target["repo"],
                    "branch": target["branch"],
                    "base": target["base"],
                    "sha": applied.get("sha"),
                    "review": applied.get("review"),
                    "summary": (ap.get("outcome") or {}).get("summary"),
                    "verification": [v for v in [applied.get("check"), applied.get("review")] if v],
                    "verified": True,
                    **({"verification_screenshots": vshots} if vshots else {}),
                })
            except Exception as exc:  # noqa: BLE001 - a callback issue never blocks autopilot completion
                _log(sr, "callback_failed", run_id=row["run_id"], item=ap["item"]["id"],
                     callback_event="work_item.merged", error=f"{type(exc).__name__}: {exc}")
    elif accepted is not None and accepted.get("ok") and not accepted.get("pre_review"):
        ap["accepted"] = "agent"
        out["accepted"].append({
            "run_id": row["run_id"],
            "review": accepted.get("review"),
            **({"reviews": accepted["reviews"]} if accepted.get("reviews") else {}),
        })
        _resolve_ops_recovery_for_run(
            sr, run_id=row["run_id"], work_item_id=row.get("work_item_ref"), reason="accepted", now=cur_now,
        )
        if on_completed is not None:
            vshots = _ingest_outcome_screenshots(sr, row, ap, out)
            try:
                cb_repo = (target["repo"] if len(changed) == 1
                           else ", ".join(e["name"] for e in changed))
                on_completed(ap["item"]["id"], "work_item.accepted", {
                    "run_id": row["run_id"],
                    "repo": cb_repo,
                    **({"repos": [
                        {"name": e["name"], "repo": e["repo"], "branch": e["branch"], "base": e["base"]}
                        for e in changed
                    ]} if len(changed) > 1 else {}),
                    "branch": target["branch"],
                    "base": target["base"],
                    "review": accepted.get("review"),
                    "summary": (ap.get("outcome") or {}).get("summary"),
                    "verification": [v for v in [accepted.get("review")] if v],
                    "verified": True,
                    **({"verification_screenshots": vshots} if vshots else {}),
                })
            except Exception as exc:  # noqa: BLE001 - a callback issue never blocks autopilot completion
                _log(sr, "callback_failed", run_id=row["run_id"], item=ap["item"]["id"],
                     callback_event="work_item.accepted", error=f"{type(exc).__name__}: {exc}")
    else:
        is_hard_gate = bool(
            (applied is not None and (applied.get("sha") or applied.get("code") in failure_triage.HARD_GATE_ERROR_CODES))
            or (accepted is not None and accepted.get("code") in failure_triage.HARD_GATE_ERROR_CODES)
        )
        allow, block_reason = pre_hitl_guard(
            sr, store, row=row, work_item_id=row.get("work_item_ref"),
            repo=target.get("repo"), branch=target.get("branch"), base=target.get("base"),
            base_branch=target.get("base_branch") or ap.get("base_branch"),
            repos=changed,
            outcome=ap.get("outcome"), hard_gate=is_hard_gate,
        )
        if not allow:
            if block_reason == "already_merged":
                _resolve_ops_recovery_for_run(
                    sr, run_id=row["run_id"], work_item_id=row.get("work_item_ref"),
                    reason="already_merged", now=cur_now,
                )
                _log(
                    sr, "pre_hitl_guard_blocked", gate="H4", run_id=row["run_id"],
                    work_item=row.get("work_item_ref"), code=failure_code or None, reason=block_reason,
                )
            else:
                _record_pre_hitl_guard_block(
                    sr, gate="H4", row=row, code=failure_code or None, reason=block_reason or "blocked", now=cur_now,
                )
            return False
        is_ops_or_exhausted_h4 = bool(
            failure_code in structured_hitl.OPS_ERROR_CODES
            or (
                failure_code in _H4_RECOVERABLE_CODES
                and failure_code not in ("check_failed", "review_must_fix")
            )
        )
        if not is_hard_gate and failure_code and is_ops_or_exhausted_h4:
            h4_targets = (
                list(changed)
                if changed
                else ([{"repo": target.get("repo"), "branch": row.get("branch")}] if target.get("repo") else [])
            )
            hitl.record_ops_recovery(
                sr,
                code=failure_code,
                title=f"{items.ref(row)}: {failure_code}",
                detail=str((raw_failure_res or {}).get("detail") or ""),
                source="autopilot:self_apply" if is_applied_failure else "autopilot:accept",
                action="retry",
                work_item_id=row.get("work_item_ref"),
                run_id=row["run_id"],
                branch_head=_branch_heads_binding(h4_targets),
                now=cur_now,
            )
            return False
        human_review_required = not is_hard_gate
        h4_outcome = ap.get("outcome")
        if review_info is not None:
            base_outcome = (
                h4_outcome
                if (isinstance(h4_outcome, dict) and "summary" in h4_outcome)
                else _outcome(sr, row)
            )
            h4_outcome = {**base_outcome, **review_info}
        h4_item = items.h4(
            row, target["repo"], target["base"], applied, folder, accepted,
            h4_outcome, changed=changed if len(changed) > 1 else None,
            auto_continue_stopped=ap.get("auto_continue_stopped"),
            auto_continue_attempts=int(ap.get("auto_continue_attempts") or 0),
            auto_accept=ap.get("auto_accept"),
            human_review_required=human_review_required,
            review_info=review_info,
        )
        if h4_item.get("channel") != "ops_recovery":
            opened.append(h4_item["id"])
        if applied is not None and applied.get("sha"):
            ft_rec = failure_triage.upsert_failure(
                sr,
                source="self_apply_failed",
                primary_id=row["run_id"],
                episode=str(applied["sha"]),
                code=str(applied.get("code") or "post_merge_failed"),
                work_item=ap["item"]["id"],
                run_id=row["run_id"],
                error_code=str(applied.get("code") or "post_merge_failed"),
                error_detail=str(applied.get("detail") or ""),
                failure_trace=[f"post-merge self_apply failure on {applied['sha']}: {applied.get('code')}"],
                meta={"post_merge_sha": applied["sha"], "rollback_ref": applied.get("rollback_ref")},
                now=now,
            )
            failure_triage.update_failure(
                sr, ft_rec["failure_key"], state="escalated_hitl", hitl_id=h4_item["id"], now=now,
            )
    return False


def _finished(sr: Path, store: RunStore, items: _Items, out: dict,
              intake_repro: Callable[[str, dict], Any] | None = None,
              self_apply: Callable[[str, str], dict | None] | None = None,
              accept: Callable[[str, str, str, str], dict | None] | None = None,
              sched_cfg: dict | None = None, now: dt.datetime | None = None,
              on_completed: Callable[[str, str, dict], Any] | None = None,
              intake_prep_record: Callable[[str, dict], Any] | None = None,
              resolve_repo: Callable[[str], Path | None] | None = None,
              intake_auto_dedup: Callable[..., Any] | None = None,
              cfg: dict | None = None,
              reader: Any = None,
              intake_close_nothing_to_do: Callable[..., Any] | None = None,
              intake_create_cleanups: Callable[..., Any] | None = None,
              intake_mark_stale_decision: Callable[..., Any] | None = None) -> None:
    """Rows that ended since the last tick: denials -> one GATE item, ready -> H4 (after the branch
    check), manual -> H6. A run that stopped for the owner (`run_outcome.ASKING`) is manual whatever it
    committed. A ready branch of loome's own repository with `delivery.repositories.<repo>.auto_accept`
    enabled is applied by `self_apply` instead (D-4ba728c7, D-2d0de44c); H4 opens only when its check,
    review or a later step stops it. Another repository's branch goes to `accept` (auto-accepted when
    `review_gate == auto`, or pre-reviewed before opening H4 when `review_gate == required` and
    `auto_accept` is not `false`). Quota-waiting rows are `quota_runs`' and never touched here."""
    active_maint_list, reaped_list = _poll_self_apply_all(sr, now=now, reader=reader)
    out["active_self_applies"] = list(active_maint_list)
    if active_maint_list:
        out["active_maintenance"] = active_maint_list[0]
    _refresh_out_budget(out, self_apply_count=len(active_maint_list))
    active_by_run_id = {m["run_id"]: m for m in active_maint_list if m.get("run_id")}
    active_branches = {m.get("branch") for m in active_maint_list if m.get("branch")}
    reaped_by_run_id = {r["run_id"]: r for r in reaped_list if r.get("run_id")}
    consumed_reaped_ids: set[str] = set()
    sa_cfg = (cfg or {}).get("self_apply") or {}
    max_self_apply_parallel = int(sa_cfg.get("max_parallel") or 3)
    if _is_heavy_throttle(out.get("admission")):
        max_self_apply_parallel = min(max_self_apply_parallel, 1)
    adm_allows_launch = out.get("admission") is None or bool((out.get("admission") or {}).get("admit", True))
    for status in ("ready", "manual", "waiting"):
        for row in _rows(store, status):
            if status == "waiting" and row.get("wait_reason") in TIMED_WAITS:
                continue
            sa = _sa(row)
            ap = _ap(sa)
            initial_custody = ap.get("custody")
            if initial_custody in ("releasing", "released"):
                continue
            if ap.get("diagnose"):
                continue  # handled exclusively by _diagnose_finished
            if ap.get("repro") and status in ("ready", "manual"):
                # Handled once, even when `_escalate` already made it manual with an H6 item.
                if ap.get("repro_done"):
                    continue
                opened = [] if ap.get("processed") == status else _raise_denials(row, sa, items, out)
                opened += _repro_finished(sr, store, items, row, status, intake_repro, out, resolve_repo)
                ap["items"] = [*ap.get("items", []), *opened]
                ap["processed"], ap["cleaned"], ap["repro_done"] = status, True, True
                if not store.transition(row["run_id"], [status], "done", start_args=sa,
                                        exclude_custody=("releasing", "released")):
                    store.set_fields_if_custody_not(row["run_id"], status, ("releasing", "released"), start_args=sa)
                continue
            if ap.get("prep") and status in ("ready", "manual"):
                if ap.get("prep_done"):
                    continue
                opened = [] if ap.get("processed") == status else _raise_denials(row, sa, items, out)
                prep_succeeded = _prep_finished(
                    sr, row, status, intake_prep_record, out, resolve_repo,
                    items=items, intake_auto_dedup=intake_auto_dedup,
                    intake_close_nothing_to_do=intake_close_nothing_to_do,
                    intake_mark_stale_decision=intake_mark_stale_decision,
                )
                ap["items"] = [*ap.get("items", []), *opened]
                ap["processed"], ap["cleaned"], ap["prep_done"] = status, True, True
                if prep_succeeded and status == "ready" and not row.get("error_code"):
                    for prep_src in ("prep_failed", "failure_triage:prep_failed", "autopilot:prepare_failed"):
                        _resolve_ops_recovery_for_run(
                            sr, run_id=row["run_id"], work_item_id=row.get("work_item_ref"),
                            source=prep_src, reason="prep_succeeded", now=now,
                        )
                if not store.transition(row["run_id"], [status], "done", start_args=sa,
                                        exclude_custody=("releasing", "released")):
                    store.set_fields_if_custody_not(row["run_id"], status, ("releasing", "released"), start_args=sa)
                continue
            if ap.get("processed") == status:
                continue
            # Resume a run whose detached self-apply is pending (still running, just reaped, or missing).
            if status == "ready" and ap.get("self_apply_pending"):
                if row["run_id"] in active_by_run_id:
                    continue
                if row["run_id"] in reaped_by_run_id:
                    consumed_reaped_ids.add(row["run_id"])
                    applied = reaped_by_run_id[row["run_id"]]["result"]
                else:
                    applied = {"ok": False, "code": "apply_error",
                               "detail": "active self-apply state disappeared before completion"}
                target = ap.pop("self_apply_target", None) or {"repo": ap.get("repo"), "branch": ap.get("branch"), "base": ap.get("base")}
                changed = ap.pop("self_apply_changed", None) or [target]
                gate_raised = bool(ap.pop("self_apply_gate_raised", False) or ap.pop("denials_gate_raised", False))
                is_stranded = bool(ap.pop("stranded_self_apply", False))
                ap.pop("self_apply_pending", None)
                if is_stranded:
                    _settle_stranded_self_apply(
                        sr, store, items, row, sa, ap, cfg, out, now or _utcnow(),
                        target, applied, on_completed=on_completed,
                    )
                    continue
                opened = []
                ap["phase"] = "review"
                ap.pop("accepted", None)
                ap.pop("pre_review", None)
                ap.pop("review", None)
                ap.pop("reviews", None)
                if _settle_self_apply_result(
                    sr, store, items, row, sa, ap, cfg, out, now, on_completed,
                    target, changed, applied, None, opened, gate_raised,
                ):
                    continue
                ap["processed"] = status
                ap["phase"] = "settled"
                ap["items"] = [*ap.get("items", []), *opened]
                store.set_fields_if_custody_not(row["run_id"], status, ("releasing", "released"), start_args=sa)
                continue
            opened = _raise_denials(row, sa, items, out)
            gate_raised = bool(opened or ap.get("denials_gate_raised"))
            final = status
            if status != "waiting":
                fresh_outcome = _outcome(sr, row)
                if not ((ap.get("cleaned") or ap.get("h4_recovery_requeued"))
                        and isinstance(ap.get("outcome"), dict)
                        and ap["outcome"].get("structured")
                        and not fresh_outcome.get("structured")):
                    ap["outcome"] = fresh_outcome
            if status == "ready" and ap.get("item"):
                ap.pop("auto_continue_stopped", None)
                ap["phase"] = "verify"
                asks = run_outcome.asks(ap["outcome"])
                ac_stopped_now = False
                if _is_plain_workspace(row, ap):
                    code = _head_code(row)
                    if code in (None, "no_commits") and asks:
                        code = asks
                    elif code is None and ap["outcome"]["outcome"] == "nothing_to_do":
                        code = "nothing_to_do"
                    if code is None and ap["outcome"].get("left"):
                        if _maybe_auto_continue(
                            sr, store, row, sa, ap, cfg, out, now, reason="left", gate_raised=gate_raised,
                        ) in ("continued", "transition_failed"):
                            continue
                        ac_stopped_now = bool(ap.get("auto_continue_stopped"))
                    if code:
                        if not store.transition(row["run_id"], ["ready"], "manual", error_code=code, error_detail=code,
                                                start_args=sa,
                                                exclude_custody=("releasing", "released")):
                            continue
                        if code == "no_commits":
                            cur_row = store.get_run(row["run_id"])
                            if cur_row is not None and _handle_manual_timeout_or_runner(
                                sr, store, cur_row, sa, ap, code, out, now,
                            ):
                                continue
                        final = "manual"
                        out["manual"].append({"run_id": row["run_id"], "code": code})
                        guard_row = store.get_run(row["run_id"]) or row
                        allow, block_reason = pre_hitl_guard(
                            sr, store, row=guard_row,
                            work_item_id=row.get("work_item_ref"), code=code,
                            outcome=ap.get("outcome"),
                            hard_gate=code in failure_triage.HARD_GATE_ERROR_CODES,
                        )
                        if allow:
                            h6_item = _open_h6_safe(
                                sr, store, items, guard_row, sa, ap, code, now, persist=False,
                            )
                            if h6_item is not None and h6_item.get("channel") != "ops_recovery":
                                opened.append(h6_item["id"])
                        else:
                            final = _apply_h6_guard_suppression(
                                sr, store, guard_row, sa, ap, code, block_reason or "blocked",
                                out, now, persist=False,
                            )
                    else:
                        ap["phase"] = "review"
                        ap.pop("accepted", None)
                        ap.pop("pre_review", None)
                        ap.pop("review", None)
                        ap.pop("reviews", None)
                        ap.pop("safety_paths", None)
                        folder = f"no git repository; the run directory stays at {row.get('worktree')}."
                        allow, block_reason = pre_hitl_guard(
                            sr, store, row=row, work_item_id=row.get("work_item_ref"),
                            outcome=ap.get("outcome"), hard_gate=False,
                        )
                        if allow:
                            opened.append(items.h4(row, None, None, None, folder, None, ap["outcome"],
                                                   plain_workspace=True,
                                                   auto_continue_stopped=ap.get("auto_continue_stopped"),
                                                   auto_continue_attempts=int(ap.get("auto_continue_attempts") or 0),
                                                   human_review_required=True)["id"])
                        else:
                            _record_pre_hitl_guard_block(
                                sr, gate="H4", row=row, code=None, reason=block_reason or "blocked", now=now,
                            )
                else:
                    brought_retry_changed: list[dict] | None = None
                    if ((ap.get("cleaned") or ap.get("h4_recovery_requeued"))
                            and not asks
                            and _head_code(row) == "head_unreadable"):
                        cand_brought = _brought_back_changed_entries(row, ap)
                        if cand_brought:
                            brought_retry_changed = cand_brought
                    if brought_retry_changed is not None:
                        entries = brought_retry_changed
                        code = None
                        changed = brought_retry_changed
                    else:
                        entries = _repo_entries(row, ap)
                        if entries:
                            observed_list = [
                                run_outcome.verify_observed_handoff(e.get("clone"), e.get("base"))
                                for e in entries
                            ]
                            primary_obs = observed_list[0]
                            if len(observed_list) > 1:
                                ap["observed_git"] = {
                                    "commits_ahead": sum(o["commits_ahead"] for o in observed_list),
                                    "dirty_files": [f for o in observed_list for f in o["dirty_files"]],
                                    "verified": (
                                        any(o["verified"] for o in observed_list)
                                        and not any(o["dirty_files"] for o in observed_list)
                                        and all(o.get("error") is None for o in observed_list)
                                    ),
                                    "repos": observed_list,
                                }
                            else:
                                ap["observed_git"] = primary_obs
                        code = _branch_ready(row, ap)
                        if code in (None, "no_commits") and asks:
                            code = asks
                        elif code == "no_commits" and ap["outcome"]["outcome"] == "nothing_to_do":
                            code = "nothing_to_do"
                        if code in (None, "no_commits") and ap["outcome"].get("left"):
                            if _maybe_auto_continue(
                                sr, store, row, sa, ap, cfg, out, now, reason="left", gate_raised=gate_raised,
                            ) in ("continued", "transition_failed"):
                                continue
                            ac_stopped_now = bool(ap.get("auto_continue_stopped"))
                        code = code or _bring_back(row, ap)
                        changed = _changed_entries(row, ap) if not code else None
                        if not code and not changed:
                            code = "head_unreadable"
                    if code == "nothing_to_do" and ap.get("custody") not in ("releasing", "released"):
                        evidence = str((ap.get("outcome") or {}).get("evidence") or "").strip()
                        report = _work_report(row, ap) if evidence else None
                        if evidence and report is not None and report["commits"] == 0 and report["files"] == 0:
                            had_dir = bool(_inside(sr, row.get("worktree")) and Path(row["worktree"]).exists())
                            removed = _remove_clone(sr, row, ap, out, lambda: None) if had_dir else True
                            if removed:
                                if store.transition(row["run_id"], ["ready"], "done",
                                                    error_code="nothing_to_do", error_detail="nothing_to_do",
                                                    exclude_custody=("releasing", "released")):
                                    ap["cleaned"] = True
                                    out["cleaned"].append(row["run_id"])
                                    final = "done"
                                    _resolve_ops_recovery_for_run(
                                        sr, run_id=row["run_id"], work_item_id=row.get("work_item_ref"),
                                        reason="done", now=now,
                                    )
                                    followup_refs: list[str] = []
                                    raw_cleanups = (ap.get("outcome") or {}).get("follow_up_cleanups") or []
                                    if raw_cleanups and intake_create_cleanups is not None:
                                        try:
                                            created_fu = intake_create_cleanups(
                                                ap["item"]["id"], raw_cleanups, by="autopilot:cleanup_followup",
                                            ) or []
                                            for fu in created_fu:
                                                fu_ref = fu.get("full_number") or fu.get("number") or fu.get("alias") or fu.get("id")
                                                if fu_ref:
                                                    followup_refs.append(str(fu_ref))
                                            out.setdefault("cleanup_followups", []).extend(created_fu)
                                        except Exception as exc:  # noqa: BLE001 - cleanup filing never blocks settlement
                                            _log(sr, "cleanup_followup_failed", run_id=row["run_id"],
                                                 item=ap["item"]["id"], error=f"{type(exc).__name__}: {exc}")
                                    opened.append(_nothing_to_do_notice(
                                        items, row, ap["outcome"], removed_worktree=had_dir,
                                        follow_up_refs=followup_refs or None,
                                    )["id"])
                                    if on_completed is not None:
                                        vshots = _ingest_outcome_screenshots(sr, row, ap, out)
                                        cb_repo = (
                                            entries[0].get("name") or entries[0].get("repo")
                                            if len(entries) == 1
                                            else (", ".join(e.get("name") or str(e.get("repo") or "") for e in entries)
                                                  if entries else ap.get("repo"))
                                        )
                                        cb_base = entries[0].get("base") if entries else ap.get("base")
                                        try:
                                            on_completed(ap["item"]["id"], "work_item.accepted", {
                                                "run_id": row["run_id"],
                                                "repo": cb_repo,
                                                "base": cb_base,
                                                "summary": (ap.get("outcome") or {}).get("summary"),
                                                "evidence": (ap.get("outcome") or {}).get("evidence"),
                                                "nothing_to_do": True,
                                                "verified": False,
                                                **({"verification_screenshots": vshots} if vshots else {}),
                                                **({"follow_up_cleanups": followup_refs} if followup_refs else {}),
                                            })
                                        except Exception as exc:  # noqa: BLE001 - a callback issue never blocks completion
                                            _log(sr, "callback_failed", run_id=row["run_id"], item=ap["item"]["id"],
                                                 callback_event="work_item.accepted", error=f"{type(exc).__name__}: {exc}")
                                    if intake_close_nothing_to_do is not None:
                                        try:
                                            intake_close_nothing_to_do(
                                                ap["item"]["id"],
                                                by="autopilot:nothing_to_do",
                                                summary=str((ap.get("outcome") or {}).get("summary") or "nothing to do"),
                                                evidence=evidence,
                                            )
                                        except Exception as exc:  # noqa: BLE001 - closing failure never breaks run settlement
                                            _log(sr, "nothing_to_do_close_failed", run_id=row["run_id"],
                                                 item=ap["item"]["id"], error=f"{type(exc).__name__}: {exc}")
                                    code = None
                    if code:
                        if not store.transition(row["run_id"], ["ready"], "manual", error_code=code, error_detail=code,
                                                start_args=sa,
                                                exclude_custody=("releasing", "released")):
                            continue
                        if code == "no_commits":
                            cur_row = store.get_run(row["run_id"])
                            if cur_row is not None and _handle_manual_timeout_or_runner(
                                sr, store, cur_row, sa, ap, code, out, now,
                            ):
                                continue
                        final = "manual"
                        out["manual"].append({"run_id": row["run_id"], "code": code})
                        guard_row = store.get_run(row["run_id"]) or row
                        allow, block_reason = pre_hitl_guard(
                            sr, store, row=guard_row,
                            work_item_id=row.get("work_item_ref"), code=code,
                            outcome=ap.get("outcome"),
                            hard_gate=code in failure_triage.HARD_GATE_ERROR_CODES,
                        )
                        if allow:
                            h6_item = _open_h6_safe(
                                sr, store, items, guard_row, sa, ap, code, now, persist=False,
                            )
                            if h6_item is not None and h6_item.get("channel") != "ops_recovery":
                                opened.append(h6_item["id"])
                        else:
                            final = _apply_h6_guard_suppression(
                                sr, store, guard_row, sa, ap, code, block_reason or "blocked",
                                out, now, persist=False,
                            )
                    elif final != "done":  # the branch(es) are local refs in the real repo(s) now; the clone(s) are not needed
                        ap["phase"] = "review"
                        cur_now = now or _utcnow()
                        aa_policy = _auto_accept_policy_many(changed)
                        repo_aa_enabled = bool(aa_policy.get("enabled"))
                        aa_state = dict(ap.get("auto_accept") or {})
                        aa_waiting_enabled = repo_aa_enabled or bool(aa_state.get("next_retry_at"))
                        if not ac_stopped_now and aa_waiting_enabled and aa_state.get("next_retry_at"):
                            age = _age_s(aa_state["next_retry_at"], cur_now)
                            if age is not None and age < 0:
                                out.setdefault("auto_accept_waiting", []).append({
                                    "run_id": row["run_id"],
                                    "code": aa_state.get("last_code"),
                                    "next_retry_at": aa_state["next_retry_at"],
                                })
                                ap["auto_accept"] = aa_state
                                ap["items"] = [*ap.get("items", []), *opened]
                                ap["denials_gate_raised"] = gate_raised
                                store.set_fields_if_custody_not(
                                    row["run_id"], final, ("abandoned", "releasing", "released", "stopped"), start_args=sa,
                                )
                                continue
                            aa_state.pop("next_retry_at", None)
                            ap["auto_accept"] = aa_state
                        if ac_stopped_now:
                            target = changed[0]
                            applied = None
                            ap.pop("accepted", None)
                            ap.pop("pre_review", None)
                            ap.pop("review", None)
                            ap.pop("reviews", None)
                            accepted = None
                        elif len(changed) == 1:
                            target = changed[0]
                            if repo_aa_enabled and _should_run_self_apply_async(
                                self_apply, target["repo"], name=target.get("name"),
                            ):
                                if not adm_allows_launch:
                                    ap["items"] = [*ap.get("items", []), *opened]
                                    ap["denials_gate_raised"] = gate_raised
                                    ap["phase"] = "self_apply_waiting"
                                    out["skipped"].append({"run_id": row["run_id"], "reason": "admission_paused"})
                                    store.set_fields_if_custody_not(row["run_id"], "ready", ("releasing", "released"), start_args=sa)
                                    continue
                                _budget_now = out.get("budget")
                                _budget_blocks_sa = (
                                    isinstance(_budget_now, dict)
                                    and int(_budget_now.get("available") or 0) < WEIGHT_SELF_APPLY
                                )
                                if (
                                    row["run_id"] in active_by_run_id
                                    or target["branch"] in active_branches
                                    or len(active_maint_list) >= max_self_apply_parallel
                                    or _budget_blocks_sa
                                ):
                                    ap["items"] = [*ap.get("items", []), *opened]
                                    ap["denials_gate_raised"] = gate_raised
                                    ap["phase"] = "self_apply_waiting"
                                    out["skipped"].append({
                                        "run_id": row["run_id"],
                                        "reason": (
                                            "deferred_budget"
                                            if (
                                                _budget_blocks_sa
                                                and row["run_id"] not in active_by_run_id
                                                and target["branch"] not in active_branches
                                                and len(active_maint_list) < max_self_apply_parallel
                                            )
                                            else "self_apply_busy"
                                        ),
                                    })
                                    store.set_fields_if_custody_not(row["run_id"], "ready", ("releasing", "released"), start_args=sa)
                                    continue
                                try:
                                    launched_maint = _launch_self_apply_async(
                                        sr, row["run_id"], target["repo"], target["branch"],
                                        repo_name=target.get("name"),
                                        work_item_ref=row.get("work_item_ref"),
                                        now=now, reader=reader, cfg=cfg,
                                    )
                                except Exception as exc:  # noqa: BLE001 - launch failure falls back to H4
                                    applied = {"ok": False, "code": "apply_error", "detail": f"{type(exc).__name__}: {exc}"}
                                    ap.pop("accepted", None)
                                    ap.pop("pre_review", None)
                                    ap.pop("review", None)
                                    ap.pop("reviews", None)
                                    accepted = None
                                else:
                                    active_maint_list.append(launched_maint)
                                    active_by_run_id[row["run_id"]] = launched_maint
                                    active_branches.add(target["branch"])
                                    out["active_self_applies"] = list(active_maint_list)
                                    out["active_maintenance"] = active_maint_list[0]
                                    _refresh_out_budget(out, self_apply_count=len(active_maint_list))
                                    ap["items"] = [*ap.get("items", []), *opened]
                                    ap["denials_gate_raised"] = gate_raised
                                    ap["phase"] = "self_apply"
                                    ap.pop("accepted", None)
                                    ap.pop("pre_review", None)
                                    ap.pop("review", None)
                                    ap.pop("reviews", None)
                                    ap["self_apply_pending"] = True
                                    ap["self_apply_target"] = target
                                    ap["self_apply_changed"] = changed
                                    ap["self_apply_gate_raised"] = gate_raised
                                    store.set_fields_if_custody_not(row["run_id"], "ready", ("releasing", "released"), start_args=sa)
                                    continue
                            else:
                                if not repo_aa_enabled and _is_real_self_apply_for_tick(self_apply):
                                    applied = None
                                else:
                                    applied = _self_apply(
                                        self_apply, target["repo"], target["branch"],
                                        repo_name=target.get("name"),
                                    )
                                ap.pop("accepted", None)  # an earlier verdict was on other commits
                                ap.pop("pre_review", None)
                                ap.pop("review", None)
                                ap.pop("reviews", None)
                                accepted = _accept(accept, row, target) if applied is None else None
                        else:
                            target = changed[0]
                            applied = None  # NEVER do partial self_apply when multiple repos changed
                            ap.pop("accepted", None)
                            ap.pop("pre_review", None)
                            ap.pop("review", None)
                            ap.pop("reviews", None)
                            accepted = _accept_many(accept, row, changed)
                        if _settle_self_apply_result(
                            sr, store, items, row, sa, ap, cfg, out, now, on_completed,
                            target, changed, applied, accepted, opened, gate_raised,
                            ac_stopped_now=ac_stopped_now,
                        ):
                            continue
            elif status == "manual":
                code = row.get("error_code") or "manual"
                pool = row.get("pool")
                if sched_cfg is not None and pool and code in run_outcome.CONFIG_ERRORS and env_health.settings(sched_cfg)["enabled"]:
                    scope = f"pool:{pool}"
                    existing = env_health.entries(sr).get(scope)
                    if not existing or existing.get("cause") != code or existing.get("kind") != "config":
                        model = None if code in run_outcome.POOL_WIDE_ERRORS else (row.get("model") or None)
                        env_health.report(sr, scope, "config", code, "run", now or _utcnow(), sched_cfg, model=model)
                elif _handle_manual_timeout_or_runner(sr, store, row, sa, ap, code, out, now):
                    continue
                else:
                    allow, block_reason = pre_hitl_guard(
                        sr, store, row=row, work_item_id=row.get("work_item_ref"),
                        code=code, outcome=ap.get("outcome"),
                        hard_gate=code in failure_triage.HARD_GATE_ERROR_CODES,
                    )
                    if allow:
                        h6_item = _open_h6_safe(
                            sr, store, items, row, sa, ap, code, now, persist=False,
                        )
                        if h6_item is not None and h6_item.get("channel") != "ops_recovery":
                            opened.append(h6_item["id"])
                    else:
                        final = _apply_h6_guard_suppression(
                            sr, store, row, sa, ap, code, block_reason or "blocked",
                            out, now, persist=False,
                        )
            ap.pop("denials_gate_raised", None)
            ap["processed"] = final
            if final in ("ready", "manual"):
                ap["phase"] = "settled"
            ap["items"] = [*ap.get("items", []), *opened]
            end_excluded = tuple(
                c for c in ("abandoned", "releasing", "released", "stopped")
                if c != initial_custody
            )
            store.set_fields_if_custody_not(row["run_id"], final, end_excluded, start_args=sa)
    for reaped_item in reaped_list:
        if reaped_item.get("run_id") in consumed_reaped_ids:
            continue
        _log(sr, "self_apply_reaped_orphaned", run_id=reaped_item.get("run_id"), branch=reaped_item.get("branch"),
             ok=bool((reaped_item.get("result") or {}).get("ok")), code=(reaped_item.get("result") or {}).get("code"))
        out["warnings"].append(f"detached self-apply for {reaped_item.get('run_id')} finished after run left ready state")


def _cleanup(sr: Path, store: RunStore, out: dict) -> None:
    """A manual item row keeps its clone until every item opened for it is closed and the last H6 answer
    was `save and remove`; then its work is saved and verified, and the clone goes (D-0795a2fe). Any other
    answer ("keep folder", the old "keep waiting", none, an unreadable item) keeps it, and so does a failed
    save; both are recorded in `start_args.autopilot.save` and not tried again until `retry`."""
    for row in _rows(store, "manual"):
        sa = _sa(row)
        ap = _ap(sa)
        if ap.get("custody") in ("releasing", "released"):
            continue
        ids = ap.get("items") or []
        if ap.get("cleaned") or not ids or not _inside(sr, row.get("worktree")):
            continue
        if _effective_liveness(row) != "exited":
            out["warnings"].append(f"{row['run_id']}: process is live or unverifiable; skipping cleanup")
            continue
        try:
            items = [hitl.get(sr, i) for i in ids]
        except Exception:  # noqa: BLE001 - an unreadable item keeps the clone
            continue
        if any(i["status"] == "open" for i in items):
            continue
        asked = [i for i in items if i.get("gate") == "H6"]
        if asked and asked[-1].get("answer") in (run_outcome.ANSWER_AND_CONTINUE, RESOLVE_AND_MERGE):
            continue  # the run is about to go on in this folder
        episode = asked[-1]["id"] if asked else None  # a record of an earlier question says nothing about this one
        record = ap.get("save") or {}
        if record.get("episode") != episode:
            ap.pop("save", None)
        elif record.get("state") == "kept":
            continue
        if not asked or asked[-1].get("answer") != SAVE_AND_REMOVE:
            ap["save"] = {"state": "kept", "reason": "keep_chosen", "episode": episode, "at": _iso(_utcnow())}
            store.set_fields_if_custody_not(row["run_id"], "manual", ("releasing", "released"), start_args=sa)
            continue
        prev_custody = ap.get("custody")
        if not store.claim_release(row["run_id"], "manual"):
            continue
        def _persist() -> None:
            sa_mid = json.loads(json.dumps(sa))
            _ap(sa_mid)["custody"] = "releasing"
            store.set_fields(row["run_id"], start_args=sa_mid)
        try:
            gone = _remove_clone(sr, row, ap, out, _persist, episode)
            if gone:
                ap["cleaned"] = True
                out["cleaned"].append(row["run_id"])
            if not store.finish_cleanup(row["run_id"], sa, prev_custody):
                store.revert_release(row["run_id"], "manual", prev_custody)
        except Exception:
            store.revert_release(row["run_id"], "manual", prev_custody)
            raise


def _dirs(path: Path) -> list[Path]:
    try:
        return [p for p in path.iterdir() if p.is_dir() and not p.is_symlink()]
    except OSError:
        return []


def _unresolved_triage_run_ids(sr: Path) -> set[str]:
    """Run IDs that still have an unresolved `failure_triage` record (preserve inbox messages)."""
    out: set[str] = set()
    for rec in failure_triage.list_failures(sr, include_resolved=False):
        rid = rec.get("run_id")
        if not rid:
            continue
        if rec.get("state") == "escalated_hitl" and rec.get("hitl_id"):
            try:
                if hitl.get(sr, rec["hitl_id"]).get("status") == "closed":
                    continue
            except Exception:  # noqa: BLE001
                pass
        out.add(str(rid))
    try:
        for rec in hitl.list_ops_recovery(sr, status="open"):
            rid = (rec.get("binding") or {}).get("run_id")
            if rid:
                out.add(str(rid))
    except Exception:  # noqa: BLE001
        pass
    return out


def _prune(sr: Path, store: RunStore, now: dt.datetime, out: dict | None = None) -> None:
    """Remove prompt, answer and log files older than KEEP_DAYS, except prompts a live row needs.
    Queued messages of a `done` run, or a `failed` run with no unresolved failure triage, and messages
    older than KEEP_DAYS go too."""
    unresolved_failed = _unresolved_triage_run_ids(sr)
    for status in ("done", "failed"):
        for row in _rows(store, status):
            if status == "failed" and row["run_id"] in unresolved_failed:
                continue
            for path, _t in _queued_messages(sr, row["run_id"]):
                try:
                    path.unlink()
                    if out is not None:
                        out["dropped_messages"].append({"run_id": row["run_id"], "reason": status})
                except OSError:
                    pass
    keep: set[str] = set()
    for status in OPEN_STATUSES:
        for row in _rows(store, status):
            sa = _sa(row)
            ap = _ap(sa)
            keep.update(
                str(x)
                for x in (sa.get("prompt_file"), ap.get("orig_prompt_file"), (ap.get("resume") or {}).get("prompt_file"))
                if x
            )
            keep.update(sa.get("continuation_prompts") or ())
    cutoff = now.timestamp() - KEEP_DAYS * 86400
    for sub in ("prompts", "answers", "logs", *(f"inbox/{d.name}" for d in _dirs(ap_dir(sr) / "inbox"))):
        d = ap_dir(sr) / sub
        if not d.is_dir() or d.is_symlink():
            continue
        for f in d.iterdir():
            try:
                if (f.is_file() and not f.is_symlink() and f.stat().st_mtime < cutoff
                        and str(f) not in keep and str(f.resolve()) not in keep):
                    f.unlink()
            except OSError:
                continue
    skip_counts = _load_skip_counts(sr)
    if isinstance(skip_counts, dict) and skip_counts:
        max_age = KEEP_DAYS * 86400
        kept = {
            iid: rec for iid, rec in skip_counts.items()
            if isinstance(rec, dict)
            and (age := _age_s(rec.get("last_tick"), now)) is not None
            and age < max_age
        }
        if len(kept) != len(skip_counts):
            _save_skip_counts(sr, kept)


# -- periodic throttled phases (ready reconcile, branch sync) ----------------------------------


def _periodic_path(sr: Path) -> Path:
    return ap_dir(sr) / "periodic.json"


def _load_periodic(sr: Path) -> dict:
    try:
        data = json.loads(_periodic_path(sr).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _periodic_due(sr: Path, name: str, interval_s: float, now: dt.datetime) -> bool:
    if interval_s <= 0:
        return True
    last = (_load_periodic(sr).get(name) or {}).get("at")
    if not last:
        return True
    age = _age_s(last, now)
    return age is None or age >= interval_s


def _record_periodic(sr: Path, name: str, now: dt.datetime, summary: dict) -> None:
    data = _load_periodic(sr)
    data[name] = {"at": _iso(now), "summary": summary}
    _write_private(_periodic_path(sr), json.dumps(data, ensure_ascii=False))


def _periodic_cfg(cfg: dict, key: str, default_interval_s: int) -> tuple[bool, float]:
    section = cfg.get(key)
    enabled = True
    interval_s = float(default_interval_s)
    if isinstance(section, bool):
        enabled = section
    elif isinstance(section, dict):
        if section.get("enabled") is False:
            enabled = False
        val = section.get("interval_s")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            interval_s = float(val)
    override = cfg.get(f"{key}_interval_s")
    if isinstance(override, (int, float)) and not isinstance(override, bool):
        interval_s = float(override)
    return enabled, interval_s


def _recreate_recovery_clone(repo: Path, path: Path, branch: str, expected_sha: str) -> str | None:
    """Create a fresh isolated remoteless clone checked out at `refs/heads/<branch>` matching `expected_sha`.

    Returns `None` on success, or an error reason string on failure."""
    if not (repo.is_dir() and branch and expected_sha):
        return "recovery_clone_missing_target"
    try:
        _clone_local_no_hardlinks(repo, path)
    except AutopilotError:
        return "recovery_clone_failed"
    _git(path, "remote", "remove", "origin")
    temp_ref = "refs/loome/recovery-head"
    fetched = _git(
        path, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules",
        str(repo), f"+refs/heads/{branch}:{temp_ref}", timeout=120,
    )
    if fetched is None or fetched.returncode != 0:
        _rmtree_force(path)
        return "recovery_clone_fetch_failed"
    checked = _git(path, "checkout", "-q", "-B", branch, temp_ref, timeout=120)
    _git(path, "update-ref", "-d", temp_ref)
    if checked is None or checked.returncode != 0:
        _rmtree_force(path)
        return "recovery_clone_checkout_failed"
    sym = _git(path, "symbolic-ref", "--short", "HEAD")
    head = _git(path, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    if (sym is None or sym.returncode != 0 or sym.stdout.strip() != branch
            or head is None or head.returncode != 0 or head.stdout.strip() != expected_sha):
        _rmtree_force(path)
        return "recovery_clone_sha_mismatch"
    remotes = _git(path, "for-each-ref", "--format=%(refname)", "refs/remotes")
    if remotes is None or remotes.returncode != 0 or remotes.stdout.strip():
        _rmtree_force(path)
        return "recovery_clone_has_remotes"
    _ignore_result(path)
    return None


def _stranded_target_for_row(
    row: dict,
    ap: dict,
    resolve_repo: Callable[[str], Path | None] | None,
) -> dict | None:
    """Resolve the single target repo entry for a stranded `ready`+`settled` run, else None."""
    repos = ap.get("repos")
    if isinstance(repos, list) and len(repos) != 1:
        return None
    bb = ap.get("brought_back_entries")
    if isinstance(bb, list):
        if len(bb) != 1 or not isinstance(bb[0], dict):
            return None
        e = bb[0]
        repo, branch = e.get("repo"), e.get("branch") or row.get("branch")
        if repo and branch:
            return {
                "name": e.get("name"),
                "repo": str(repo),
                "branch": str(branch),
                "base": e.get("base") or ap.get("base"),
                "base_branch": e.get("base_branch") or ap.get("base_branch"),
            }
        return None
    repo = ap.get("repo")
    name = None
    if isinstance(repos, list) and len(repos) == 1 and isinstance(repos[0], dict):
        repo = repo or repos[0].get("repo")
        name = repos[0].get("name")
    if not repo and resolve_repo is not None:
        item_repos = (ap.get("item") or {}).get("repos") or []
        if len(item_repos) == 1:
            resolved = resolve_repo(item_repos[0])
            if resolved is not None:
                repo = str(resolved)
                name = item_repos[0]
    branch = row.get("branch")
    if not (repo and branch):
        return None
    return {
        "name": name,
        "repo": str(repo),
        "branch": str(branch),
        "base": ap.get("base"),
        "base_branch": ap.get("base_branch"),
    }


def _settle_stranded_self_apply(
    sr: Path,
    store: RunStore,
    items: _Items,
    row: dict,
    sa: dict,
    ap: dict,
    cfg: dict | None,
    out: dict,
    now: dt.datetime,
    target: dict,
    applied: dict | None,
    *,
    on_completed: Callable[[str, str, dict], Any] | None = None,
) -> None:
    """Settle a sync or reaped async `self_apply` result for a stranded `ready`+`settled` run."""
    run_id = row["run_id"]
    wi_ref = row.get("work_item_ref")
    repo_path = Path(str(target["repo"]))
    branch = str(target["branch"])
    branch_sha = _branch_head_sha(str(repo_path), branch) or ""
    next_attempt = int(ap.get("stranded_recovery_attempts") or 1)
    excluded_custody = ("abandoned", "releasing", "released", "stopped")
    transient_codes = _H4_BACKOFF_RETRY_CODES | _H4_SYNC_REBASE_CODES
    ac_enabled, _ac_max = _auto_continue_settings(cfg)
    aa_policy = _auto_accept_policy(target)
    continue_on = set(aa_policy.get("continue_on") or ())

    def _persist_settled() -> None:
        ap["processed"] = "ready"
        ap["phase"] = "settled"
        store.set_fields_if_custody_not(run_id, "ready", excluded_custody, start_args=sa)

    if applied is None:
        ap["stranded_recovery_stopped"] = "no_self_apply"
        _persist_settled()
        return
    if applied.get("review"):
        ap["review"] = applied["review"]
    if applied.get("ok"):
        ap["applied"] = applied["sha"]
        ap["stranded_recovery_state"] = "applied"
        notes = {k: applied[k] for k in ("host_settings_kept", "doctor_problems") if applied.get(k)}
        if notes:
            ap["install"] = notes
        if applied.get("safety_paths"):
            ap["safety_paths"] = applied["safety_paths"]
            notes = {**notes, "safety_paths": applied["safety_paths"]}
        out["applied"].append({"run_id": run_id, "sha": applied["sha"], **notes})
        _resolve_ops_recovery_for_run(sr, run_id=run_id, work_item_id=wi_ref, reason="applied", now=now)
        if on_completed is not None and (ap.get("item") or {}).get("id"):
            vshots = _ingest_outcome_screenshots(sr, row, ap, out)
            try:
                on_completed(ap["item"]["id"], "work_item.merged", {
                    "run_id": run_id, "repo": str(repo_path), "branch": branch,
                    "base": target.get("base"), "sha": applied.get("sha"),
                    "review": applied.get("review"),
                    "summary": (ap.get("outcome") or {}).get("summary"),
                    "verification": [v for v in [applied.get("check"), applied.get("review")] if v],
                    "verified": True,
                    **({"verification_screenshots": vshots} if vshots else {}),
                })
            except Exception as exc:  # noqa: BLE001
                _log(sr, "callback_failed", run_id=run_id, item=ap["item"]["id"],
                     callback_event="work_item.merged", error=f"{type(exc).__name__}: {exc}")
        _persist_settled()
        return
    fail_code = str(applied.get("code") or "")
    if fail_code in transient_codes and not applied.get("sha"):
        # Transient/sync failure: keep stranded_recovery_attempts/last_at and retry after cooldown.
        _persist_settled()
        return
    if ac_enabled and fail_code in continue_on and not applied.get("sha") and branch_sha:
        clone_dir = ensure_worktrees_dir(sr) / f"{_slug(run_id)}-recover-{next_attempt}"
        clone_err = _recreate_recovery_clone(repo_path, clone_dir, branch, branch_sha)
        new_dir_id: list[int] | None = None
        if clone_err is None:
            new_dir_id = _directory_id(clone_dir)
            if new_dir_id is None:
                clone_err = "recovery_clone_unreadable"
        if clone_err is None and fail_code == "rebase_conflict":
            clone_err = _prepare_rebase_base_ref(
                clone_dir, repo_path,
                base_sha=str(applied.get("base_sha") or "").strip(),
                base_branch=str(target.get("base_branch") or "main").strip(),
            )
        if clone_err is not None and os.path.lexists(clone_dir):
            _rmtree_force(clone_dir)
        orig_prompt_path = ap.get("orig_prompt_file") or sa.get("prompt_file")
        orig_task = ""
        if clone_err is None:
            try:
                pfile = Path(orig_prompt_path) if orig_prompt_path else None
                orig_task = pfile.read_text(encoding="utf-8") if pfile and pfile.is_file() and not pfile.is_symlink() else ""
            except (OSError, ValueError):
                orig_task = ""
            if not orig_task.strip():
                clone_err = "recovery_missing_prompt_file"
                _rmtree_force(clone_dir)
        if clone_err is None:
            next_sa = copy.deepcopy(sa)
            next_ap = _ap(next_sa)
            _record_brought_back(next_ap, str(repo_path), branch_sha, clone_sha=branch_sha)
            next_ap["last_continue_reason"] = fail_code
            if fail_code == "rebase_conflict":
                next_ap["allow_rebase_update"] = True
            if orig_prompt_path:
                next_ap["orig_prompt_file"] = str(orig_prompt_path)
            findings = _read_review_must_fix(sr, applied.get("review")) if fail_code == "review_must_fix" else ""
            guidance = _auto_accept_continue_prompt(
                applied, next_attempt, STRANDED_RECOVERY_MAX_ATTEMPTS, findings=findings,
            )
            prompt_path = _prompt_file(
                sr, f"{run_id}-stranded-{next_attempt}",
                _resume_text(next_ap, RESUME_PREAMBLE, orig_task, guidance),
            )
            next_ap["resume"] = {"prompt_file": prompt_path, "reason": "restart", "auto_continue": True}
            next_sa["cwd"] = str(clone_dir)
            next_sa["directory_id"] = new_dir_id
            next_sa.pop("session_id", None)
            if next_ap.get("repo") or "clone" in next_ap:
                next_ap["clone"] = str(clone_dir)
            if isinstance(next_ap.get("repos"), list) and len(next_ap["repos"]) == 1 and isinstance(next_ap["repos"][0], dict):
                next_ap["repos"][0]["clone"] = str(clone_dir)
            for k in ("processed", "phase", "cleaned", "hold_messages",
                      "auto_continue_stopped", "auto_continue_blocked_reason",
                      "auto_continue_not_resumable", "denials_gate_raised",
                      "auto_accept", "save"):
                next_ap.pop(k, None)
            if store.transition(
                run_id, ["ready"], "queued",
                error_code=None, error_detail=None, wait_reason=None, resume_after=None,
                worktree=str(clone_dir), session_id=None, start_args=next_sa,
                exclude_custody=excluded_custody,
            ):
                wake.drop(sr, f"stranded-recovery-{run_id}")
                _log(sr, "stranded_recovery_queued", run_id=run_id, code=fail_code, attempt=next_attempt)
                out.setdefault("auto_continued", []).append({
                    "run_id": run_id, "reason": fail_code,
                    "attempt": next_attempt, "max_attempts": STRANDED_RECOVERY_MAX_ATTEMPTS,
                })
                return
            _rmtree_force(clone_dir)
            return
        ap["stranded_recovery_stopped"] = clone_err
    else:
        ap["stranded_recovery_stopped"] = (
            "auto_continue_disabled"
            if (not ac_enabled and fail_code in continue_on and not applied.get("sha"))
            else f"non_recoverable:{fail_code or 'unknown'}"
        )
    if applied.get("sha") and applied.get("safety_paths"):
        ap["safety_paths"] = applied["safety_paths"]
    is_hard_gate = bool(applied.get("sha") or fail_code in failure_triage.HARD_GATE_ERROR_CODES)
    allow_h4, block_reason = pre_hitl_guard(
        sr, store, row=row, work_item_id=wi_ref,
        repo=str(repo_path), branch=branch, base=target.get("base"),
        base_branch=target.get("base_branch") or ap.get("base_branch"),
        outcome=ap.get("outcome"), hard_gate=is_hard_gate,
    )
    if not allow_h4:
        if block_reason == "already_merged":
            _resolve_ops_recovery_for_run(
                sr, run_id=run_id, work_item_id=wi_ref, reason="already_merged", now=now,
            )
            _log(
                sr, "pre_hitl_guard_blocked", gate="H4", run_id=run_id,
                work_item=wi_ref, code=fail_code or None, reason=block_reason,
            )
        else:
            _record_pre_hitl_guard_block(
                sr, gate="H4", row=row, code=fail_code or None, reason=block_reason or "blocked", now=now,
            )
    elif not is_hard_gate and fail_code and (
        fail_code in structured_hitl.OPS_ERROR_CODES
        or (
            fail_code in _H4_RECOVERABLE_CODES
            and fail_code not in ("check_failed", "review_must_fix")
        )
    ):
        hitl.record_ops_recovery(
            sr,
            code=fail_code,
            title=f"{items.ref(row)}: {fail_code}",
            detail=str(applied.get("detail") or ""),
            source="autopilot:stranded_self_apply",
            action="retry",
            work_item_id=wi_ref,
            run_id=run_id,
            branch_head=_branch_head_sha(str(repo_path), branch),
            now=now,
        )
    else:
        h4_item = items.h4(
            row, str(repo_path), target.get("base"), applied,
            "the run directory was already removed.",
            outcome=ap.get("outcome"),
            auto_continue_stopped=ap.get("stranded_recovery_stopped"),
            auto_continue_attempts=next_attempt,
            human_review_required=not is_hard_gate,
        )
        if h4_item.get("channel") != "ops_recovery":
            ap["items"] = [*ap.get("items", []), h4_item["id"]]
    _persist_settled()


def _recover_stranded_ready_runs(
    sr: Path,
    store: RunStore,
    items: _Items,
    cfg: dict,
    out: dict,
    now: dt.datetime,
    *,
    self_apply: Callable[..., dict | None] | None = None,
    resolve_repo: Callable[[str], Path | None] | None = None,
    ready_reconcile_db: Any = None,
    on_completed: Callable[[str, str, dict], Any] | None = None,
    admit: bool = True,
    reader: Any = None,
) -> None:
    """Bounded recovery for stranded `ready`+`settled` runs whose work item is still `in_progress`,
    has no open HITL item, has an unmerged local branch ahead of main, and whose old worktree was removed."""
    if ready_reconcile_db is None or self_apply is None:
        return
    try:
        hitl_by_run, open_by_record = ready_reconcile._hitl_index(sr)
    except Exception as exc:  # noqa: BLE001 - fail closed when HITL store is unreadable
        out["warnings"].append(f"stranded_recovery skipped (HITL unreadable): {type(exc).__name__}: {exc}")
        return
    work_index = ready_reconcile._WorkIndex(ready_reconcile_db)
    excluded_custody = ("abandoned", "releasing", "released", "stopped")
    # Build sibling index across open + ready + done runs to skip superseded runs and sibling open HITLs.
    sibling_runs: dict[str, list[dict]] = {}
    for st in (*OPEN_STATUSES, "ready", "done"):
        for r in _rows(store, st):
            wref = r.get("work_item_ref")
            if wref:
                sibling_runs.setdefault(str(wref), []).append(r)
    active_maint_list = [dict(x) for x in (out.get("active_self_applies") or []) if isinstance(x, dict)]
    active_by_run_id = {str(x.get("run_id")): x for x in active_maint_list if x.get("run_id")}
    active_branches = {str(x.get("branch")) for x in active_maint_list if x.get("branch")}
    sa_cfg = (cfg.get("self_apply") or {}) if isinstance(cfg, dict) else {}
    max_self_apply_parallel = int(sa_cfg.get("max_parallel") or 3)
    if _is_heavy_throttle(out.get("admission")):
        max_self_apply_parallel = min(max_self_apply_parallel, 1)
    for row in _rows(store, "ready"):
        sa = _sa(row)
        ap = _ap(sa)
        if ap.get("processed") != "ready" or ap.get("phase") != "settled":
            continue
        if ap.get("self_apply_pending") or ap.get("repro") or ap.get("prep"):
            continue
        if ap.get("stranded_recovery_stopped") or ap.get("auto_continue_stopped") or ap.get("applied") or ap.get("accepted"):
            continue
        if ap.get("auto_continue_not_resumable") or ap.get("diagnose"):
            continue
        has_escalated_latch = bool((ap.get("auto_accept") or {}).get("escalated_reason"))
        if ap.get("denials_gate_raised") or any(
            classify_denial(d) in ("EQ", "GATE") for d in (sa.get("denials") or []) if isinstance(d, dict)
        ):
            continue
        if ap.get("custody") in excluded_custody:
            continue
        if _effective_liveness(row) != "exited":
            continue
        wt = row.get("worktree")
        if wt and os.path.lexists(wt):
            continue
        wi_ref = row.get("work_item_ref")
        wi_info = work_index.lookup(wi_ref)
        if wi_info.get("work_item_status") != "in_progress":
            continue
        run_id = row["run_id"]
        row_key = (str(row.get("created_at") or ""), str(run_id))
        siblings = sibling_runs.get(str(wi_ref), []) if wi_ref else []
        if any(
            s.get("run_id") != run_id
            and (
                s.get("status") in ("queued", "running", "waiting", "interrupted")
                or (s.get("status") == "manual" and _holds_item(s))
                or (
                    s.get("status") in ("ready", "done", "manual")
                    and (str(s.get("created_at") or ""), str(s.get("run_id") or "")) > row_key
                )
            )
            for s in siblings
        ):
            continue
        run_hitl = hitl_by_run.get(run_id, [])
        open_hitl = [i for i in run_hitl if i.get("status") == "open"]
        if open_hitl:
            continue
        # Never re-apply a branch whose H4 was already answered/closed (e.g. rework/accept) or that hit a GATE item.
        if any(i.get("gate") == "H4" and i.get("status") == "closed" for i in run_hitl):
            continue
        if any(i.get("gate") == "GATE" for i in run_hitl):
            continue
        if any(
            any(i.get("status") == "open" for i in hitl_by_run.get(str(s.get("run_id")), []))
            for s in siblings
            if s.get("run_id") != run_id
        ):
            continue
        wi_keys = {str(x) for x in (wi_ref, wi_info.get("work_item_ref")) if x}
        if any(wi_keys & refs for refs in open_by_record.values()):
            continue
        target = _stranded_target_for_row(row, ap, resolve_repo)
        if target is None:
            continue
        if has_escalated_latch:
            env_health_map = _probe_targets_env_health(sr, [target], now=now)
            cur_gen = _delivery_generation(
                [target],
                h4_answer_id=_latest_h4_answer_id(sr, run_id),
                env_health_map=env_health_map,
            )
            can_break, break_reason = _should_break_escalation_latch(
                ap, current_generation=cur_gen, env_health_map=env_health_map,
            )
            if not can_break:
                continue
            _clear_escalation_latch(ap)
            if break_reason == "env_recovered":
                _resolve_ops_recovery_for_run(
                    sr, run_id=run_id, work_item_id=wi_ref, reason="env_recovered", now=now,
                )
            out.setdefault("requeued", []).append({
                "run_id": run_id, "reason": f"stranded_latch_broken:{break_reason}",
            })
        branch = target["branch"]
        if branch in ready_reconcile.PROTECTED_BRANCHES:
            continue
        repo_path = Path(target["repo"])
        if not repo_path.is_dir():
            continue
        if not _auto_accept_policy(target).get("enabled"):
            continue
        branch_sha = _branch_head_sha(str(repo_path), branch)
        if not branch_sha:
            continue
        if ready_reconcile._is_zero_commit_branch(branch_sha, target.get("base"), ap.get("observed_git")):
            continue
        target_refs = ready_reconcile.target_refs_for_repo(
            repo_path, base=target.get("base"), base_branch=target.get("base_branch"),
        )
        if not target_refs:
            continue
        is_merged, _mreason, _mref = ready_reconcile.check_merged(repo_path, branch_sha, target_refs)
        if is_merged:
            continue
        ap.setdefault("repo", str(repo_path))
        attempts = int(ap.get("stranded_recovery_attempts") or 0)
        if attempts >= STRANDED_RECOVERY_MAX_ATTEMPTS:
            ap["stranded_recovery_stopped"] = "max_attempts"
            hitl.record_ops_recovery(
                sr,
                code="stranded_recovery_exhausted",
                title=f"{items.ref(row)}: stranded_recovery_exhausted",
                detail=f"Stranded ready run failed after {attempts} recovery attempt(s).",
                source="autopilot:stranded_recovery",
                action="triage",
                work_item_id=wi_ref,
                run_id=run_id,
                branch_head=branch_sha,
                now=now,
            )
            store.set_fields_if_custody_not(run_id, "ready", excluded_custody, start_args=sa)
            continue
        last_at = ap.get("stranded_recovery_last_at")
        if last_at:
            age = _age_s(last_at, now)
            if age is not None and age < STRANDED_RECOVERY_COOLDOWN_S:
                continue
        next_attempt = attempts + 1
        ap["stranded_recovery_attempts"] = next_attempt
        ap["stranded_recovery_last_at"] = _iso(now)
        if _should_run_self_apply_async(self_apply, str(repo_path), name=target.get("name")):
            _budget_now = out.get("budget")
            _budget_blocks_sa = (
                isinstance(_budget_now, dict)
                and int(_budget_now.get("available") or 0) < WEIGHT_SELF_APPLY
            )
            if (not admit or run_id in active_by_run_id
                    or branch in active_branches
                    or len(active_maint_list) >= max_self_apply_parallel
                    or _budget_blocks_sa):
                continue
            try:
                launched_maint = _launch_self_apply_async(
                    sr, run_id, str(repo_path), branch,
                    repo_name=target.get("name"), work_item_ref=wi_ref,
                    now=now, reader=reader, cfg=cfg,
                )
            except Exception as exc:  # noqa: BLE001
                applied = {"ok": False, "code": "apply_error", "detail": f"{type(exc).__name__}: {exc}"}
            else:
                active_maint_list.append(launched_maint)
                active_by_run_id[run_id] = launched_maint
                active_branches.add(branch)
                out["active_self_applies"] = list(active_maint_list)
                out["active_maintenance"] = active_maint_list[0]
                _refresh_out_budget(out, self_apply_count=len(active_maint_list))
                ap.pop("processed", None)
                wt_str = row.get("worktree")
                if isinstance(wt_str, str) and wt_str.strip() and Path(wt_str).is_dir():
                    ap.pop("verification_screenshots_ingested", None)
                    ap.pop("verification_screenshots_key", None)
                    ap.pop("verification_screenshots", None)
                ap["phase"] = "self_apply"
                ap["self_apply_pending"] = True
                ap["stranded_self_apply"] = True
                ap["self_apply_target"] = target
                ap["self_apply_changed"] = [target]
                ap["self_apply_gate_raised"] = bool(ap.get("denials_gate_raised"))
                store.set_fields_if_custody_not(run_id, "ready", excluded_custody, start_args=sa)
                continue
        else:
            applied = _self_apply(self_apply, str(repo_path), branch, repo_name=target.get("name"))
        _settle_stranded_self_apply(
            sr, store, items, row, sa, ap, cfg, out, now, target, applied, on_completed=on_completed,
        )


def _reconcile_merged_phase(
    sr: Path, cfg: dict, now: dt.datetime, out: dict, store: RunStore,
    resolve_repo: Callable[[str], Path | None] | None = None,
    intake_reconcile_merged: Callable[..., dict | None] | None = None,
) -> None:
    if intake_reconcile_merged is None:
        return
    enabled, interval_s = _periodic_cfg(cfg, "reconcile_merged", stale_guardrails.DEFAULT_RECONCILE_MERGED_INTERVAL_S)
    if not enabled or not _periodic_due(sr, "reconcile_merged", interval_s, now):
        return
    rm_cfg = cfg.get("reconcile_merged") if isinstance(cfg.get("reconcile_merged"), dict) else {}
    min_age_hours = float(rm_cfg.get("min_age_hours", stale_guardrails.DEFAULT_RECONCILE_MERGED_MIN_AGE_HOURS))
    commit_window = int(rm_cfg.get("commit_window", stale_guardrails.DEFAULT_RECONCILE_MERGED_COMMIT_WINDOW))
    busy = _busy(store)
    res = intake_reconcile_merged(
        resolve_repo=resolve_repo, busy_ids=busy, apply=True,
        min_age_hours=min_age_hours, commit_window=commit_window, now_dt=now,
    )
    if not isinstance(res, dict):
        return
    summary = {
        "scanned": int(res.get("scanned") or 0),
        "matched": int(res.get("matched") or 0),
        "flagged": len(res.get("flagged") or []),
        "skipped": int(res.get("skipped") or 0),
    }
    _record_periodic(sr, "reconcile_merged", now, summary)
    out["reconcile_merged"] = summary


def _ready_reconcile_phase(
    sr: Path, cfg: dict, now: dt.datetime, out: dict,
    ready_reconcile_db: Any = None, resolve_repo: Callable[[str], Path | None] | None = None,
) -> None:
    enabled, interval_s = _periodic_cfg(cfg, "ready_reconcile", ready_reconcile.DEFAULT_INTERVAL_S)
    if not enabled or not _periodic_due(sr, "ready_reconcile", interval_s, now):
        return
    res = ready_reconcile.reconcile(sr, db=ready_reconcile_db, apply=True, now=now, resolve_repo=resolve_repo)
    summary = {"counts": res["counts"], "archived": [a["run_id"] for a in res["archived"]]}
    synced = res.get("synced_done")
    if synced:
        summary["synced_done"] = synced
        for warn in synced.get("warnings") or []:
            out["warnings"].append(warn)
    _record_periodic(sr, "ready_reconcile", now, summary)
    out["ready_reconcile"] = summary


def _sync_completed_phase(
    sr: Path, cfg: dict, store: RunStore, now: dt.datetime, out: dict,
    ready_reconcile_db: Any = None,
) -> None:
    enabled, _interval_s = _periodic_cfg(cfg, "ready_reconcile", ready_reconcile.DEFAULT_INTERVAL_S)
    if not enabled or ready_reconcile_db is None or out.get("ready_reconcile") is not None:
        return
    synced = ready_reconcile.sync_completed_work(sr, store=store, db=ready_reconcile_db, now=now)
    if synced.get("work_items"):
        out["synced_done"] = synced
    for warn in synced.get("warnings") or []:
        out["warnings"].append(warn)


def _branch_sync_phase(sr: Path, cfg: dict, now: dt.datetime, out: dict) -> None:
    enabled, interval_s = _periodic_cfg(cfg, "branch_sync", branch_sync.DEFAULT_INTERVAL_S)
    if not enabled or not _periodic_due(sr, "branch_sync", interval_s, now):
        return
    res = branch_sync.sync_all(sr, check_only=False, now=now)
    summary = {"total": res["total"], "counts": res["counts"]}
    _record_periodic(sr, "branch_sync", now, summary)
    out["branch_sync"] = summary


def _worktree_gc_phase(
    sr: Path, cfg: dict, now: dt.datetime, out: dict, db: Any = None,
    project_root: Path | str | Callable[[], Path | str | None] | None = None,
) -> None:
    enabled, interval_s = _periodic_cfg(cfg, "worktree_gc", worktree_gc.DEFAULT_INTERVAL_S)
    if not enabled or not _periodic_due(sr, "worktree_gc", interval_s, now):
        return
    if _is_heavy_throttle(out.get("admission")):
        out["worktree_gc"] = {"skipped": True, "reason": "deferred_throttled"}
        _log(sr, "worktree_gc_deferred", reason="deferred_throttled")
        return
    use_qos = bool(cfg.get("maintenance_qos", True))
    wrapper = (lambda argv: _wrap_background_cmd(argv, pinned=True)) if use_qos else None
    raw_proj = project_root() if callable(project_root) else project_root
    proj_root = Path(raw_proj) if raw_proj else None
    delivery_cfg = delivery_config.load(cwd=proj_root).delivery
    wgc_cfg = cfg.get("worktree_gc") if isinstance(cfg.get("worktree_gc"), dict) else {}
    budget_s = wgc_cfg.get("budget_s", worktree_gc.DEFAULT_BUDGET_S)
    max_actions = wgc_cfg.get("max_actions", worktree_gc.DEFAULT_MAX_ACTIONS)
    res = worktree_gc.gc(
        sr, db=db, apply=True, now=now, config=cfg, cmd_wrapper=wrapper,
        delivery_cfg=delivery_cfg, budget_s=budget_s, max_actions=max_actions,
    )
    summary: dict[str, Any] = {"counts": res["counts"], "roots": res["roots"]}
    if res.get("partial"):
        summary["partial"] = True
        if res.get("stop_reason"):
            summary["stop_reason"] = res["stop_reason"]
    counts = res.get("counts") or {}
    actions_made = sum(
        int(counts.get(k) or 0)
        for k in ("reclaimed", "artifacts_stripped", "broken_removed", "empty_removed", "tmp_removed")
    )
    if not res.get("partial") or actions_made == 0:
        _record_periodic(sr, "worktree_gc", now, summary)
    out["worktree_gc"] = summary


def _telemetry_triage_phase(
    sr: Path, cfg: dict, items: _Items, now: dt.datetime, out: dict,
    intake_telemetry_triage: Callable[..., dict | None] | None,
) -> None:
    if intake_telemetry_triage is None:
        return
    enabled, interval_s = _periodic_cfg(cfg, "telemetry_triage", telemetry_triage.DEFAULT_INTERVAL_S)
    if not enabled or not _periodic_due(sr, "telemetry_triage", interval_s, now):
        return
    res = intake_telemetry_triage(sr=sr, config=cfg, now_dt=now, hitl_open=items.open_telemetry_proposal)
    if not isinstance(res, dict):
        return
    summary = {
        "priority": res.get("priority"),
        "counts": res.get("counts"),
        "promoted": [p.get("cluster_ref") for p in (res.get("promoted") or []) if isinstance(p, dict)],
        "proposals": [p.get("cluster_key") for p in (res.get("proposals") or []) if isinstance(p, dict)],
    }
    _record_periodic(sr, "telemetry_triage", now, summary)
    out["telemetry_triage"] = summary


def _batched_full_suite_repos(
    resolve_repo: Callable[[str], Path | None] | None,
    project_root: Path | str | Callable[[], Path | str | None] | None,
) -> list[tuple[str, Path, dict, Any]]:
    """Discover `(repo_name, repo_path, rc, conf)` entries configured for `full_suite: "batched"`."""
    import config as cfg_mod
    import testing as testing_mod

    raw_proj = project_root() if callable(project_root) else project_root
    proj_root = Path(raw_proj) if raw_proj else None
    proj_conf = None
    if proj_root is not None and proj_root.is_dir():
        try:
            proj_conf = cfg_mod.load(cwd=proj_root, ignore_env=True)
        except cfg_mod.ConfigError:
            proj_conf = None

    targets: list[tuple[str, Path, dict, Any]] = []
    seen: set[str] = set()

    if proj_conf is not None:
        tests_cfg = proj_conf.delivery.get("tests")
        if isinstance(tests_cfg, dict):
            for rname in sorted(tests_cfg):
                try:
                    rc = testing_mod.repo_config(proj_conf, rname)
                except testing_mod.TestsError:
                    continue
                if rc.get("full_suite") != "batched":
                    continue
                rpath = resolve_repo(rname) if callable(resolve_repo) else None
                if rpath is None and proj_root is not None and (proj_conf.project == rname or proj_root.name == rname):
                    rpath = proj_root
                if rpath is not None:
                    targets.append((rname, Path(rpath), rc, proj_conf))
                    seen.add(rname)

    if "loome" not in seen:
        loome_path: Path | None = None
        if callable(resolve_repo):
            res = resolve_repo("loome")
            loome_path = Path(res) if res is not None else None
        elif proj_root is not None and _is_loome_checkout_dir(proj_root):
            loome_path = proj_root
        if loome_path is not None and _is_loome_checkout_dir(loome_path):
            dev_cfg = loome_path / "dev" / "loome-project.json"
            if dev_cfg.is_file() and not dev_cfg.is_symlink():
                try:
                    loome_conf = cfg_mod.load(explicit=str(dev_cfg), cwd=loome_path, ignore_env=True)
                    if "loome" in (loome_conf.delivery.get("tests") or {}):
                        loome_rc = testing_mod.repo_config(loome_conf, "loome")
                        if loome_rc.get("full_suite") == "batched":
                            targets.append(("loome", loome_path, loome_rc, loome_conf))
                            seen.add("loome")
                except (cfg_mod.ConfigError, testing_mod.TestsError):
                    pass

    return targets


def _path_matches(raw_path: Any, target_resolved: Path) -> bool:
    if not isinstance(raw_path, str) or not raw_path:
        return False
    try:
        return Path(raw_path).resolve() == target_resolved
    except OSError:
        return raw_path == str(target_resolved)


def _row_touches_repo(row: dict, repo_name: str, repo_path: Path) -> bool:
    try:
        target_resolved = repo_path.resolve()
    except OSError:
        target_resolved = repo_path
    if row.get("repo_name") == repo_name or _path_matches(row.get("repo"), target_resolved):
        return True
    ap = _ap(_sa(row))
    if ap.get("repo_name") == repo_name or _path_matches(ap.get("repo"), target_resolved):
        return True
    item_repos = (ap.get("item") or {}).get("repos") or []
    if any(store_model.parse_repo_ref(r)[0] == repo_name for r in item_repos if isinstance(r, str)):
        return True
    for entry in ap.get("repos") or []:
        if entry == repo_name:
            return True
        if isinstance(entry, dict) and (entry.get("name") == repo_name or _path_matches(entry.get("repo"), target_resolved)):
            return True
    return False


def _active_runs_for_repo(
    sr: Path,
    store: RunStore,
    repo_name: str,
    repo_path: Path,
    now: dt.datetime,
) -> int:
    try:
        target_resolved = repo_path.resolve()
    except OSError:
        target_resolved = repo_path
    count = 0
    for status in ("running", "queued"):
        for row in _rows(store, status):
            if _row_touches_repo(row, repo_name, repo_path):
                count += 1
    seen_self_apply_ids: set[str] = set()
    for view in _read_active_self_applies(sr, now=now):
        v_repo = view.get("repo") or ""
        if (
            view.get("repo_name") == repo_name
            or _path_matches(v_repo, target_resolved)
            or (v_repo and Path(v_repo).name == repo_name)
        ):
            count += 1
            rid = view.get("run_id")
            if rid:
                seen_self_apply_ids.add(str(rid))
    for row in _rows(store, "ready"):
        if row["run_id"] in seen_self_apply_ids:
            continue
        ap = _ap(_sa(row))
        if (ap.get("self_apply_pending") or ap.get("phase") == "self_apply_waiting") and _row_touches_repo(
            row, repo_name, repo_path
        ):
            count += 1
    return count


def _read_clean_repo_head(repo_path: Path) -> str | None:
    if not repo_path.is_dir():
        return None
    head_proc = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "HEAD"],
        capture_output=True, text=True, timeout=15,
    )
    if head_proc.returncode != 0:
        return None
    head_sha = (head_proc.stdout or "").strip()
    if not head_sha:
        return None
    dirty_proc = subprocess.run(
        ["git", "-C", str(repo_path), "status", "--porcelain"],
        capture_output=True, text=True, timeout=15,
    )
    if dirty_proc.returncode != 0 or (dirty_proc.stdout or "").strip():
        return None
    return head_sha


def _batched_test_jobs(jobs: int | None = None) -> str:
    """Resolve `LOOME_TEST_JOBS` for the solo batched full-suite worker without inheriting launchd's low cap."""
    if isinstance(jobs, int) and not isinstance(jobs, bool) and jobs > 0:
        return str(jobs)
    env_override = os.environ.get("LOOME_BATCHED_TEST_JOBS", "").strip()
    if env_override:
        try:
            parsed = int(env_override)
            if parsed > 0:
                return str(parsed)
        except ValueError:
            pass
    cpus = os.cpu_count() or 4
    return str(max(1, min(cpus, 8, max(4, cpus // 2))))


def _run_batched_full_suite_cmd(
    repo_path: Path,
    head_sha: str,
    full_cmd: str,
    timeout_s: int,
    *,
    count_pattern: str | None = None,
    jobs: int | None = None,
) -> tuple[str, float, str]:
    tmp = Path(tempfile.mkdtemp(prefix="loome-full-suite-"))
    wt = tmp / "wt"
    wt_created = False
    try:
        added = subprocess.run(
            ["git", "-C", str(repo_path), "worktree", "add", "--detach", str(wt), head_sha],
            capture_output=True, text=True, timeout=60,
        )
        if added.returncode != 0 or not wt.is_dir():
            detail = (added.stderr or added.stdout or "").strip()[-500:]
            return "error", 0.001, f"worktree_failed: {detail}"
        wt_created = True
        env = dict(os.environ)
        env["LOOME_TEST_JOBS"] = _batched_test_jobs(jobs)
        try:
            sys.stdout.write(
                f"[batched-full-suite] start repo={repo_path.name} head={head_sha[:8]} "
                f"jobs={env['LOOME_TEST_JOBS']} timeout={timeout_s}s cmd={full_cmd}\n"
            )
            sys.stdout.flush()
        except OSError:
            pass
        t0 = time.monotonic()
        proc: subprocess.Popen | None = None
        timed_out = False
        chunks: list[str] = []

        def _drain(stream: Any) -> None:
            if stream is None:
                return
            try:
                while True:
                    chunk = stream.read(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    try:
                        sys.stdout.write(chunk)
                        sys.stdout.flush()
                    except OSError:
                        pass
            except (OSError, ValueError):
                pass

        try:
            proc = subprocess.Popen(
                full_cmd,
                shell=True,
                cwd=str(wt),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
                env=env,
            )
            reader = threading.Thread(target=_drain, args=(proc.stdout,), daemon=True)
            reader.start()
            try:
                proc.wait(timeout=max(1, int(timeout_s)))
            except subprocess.TimeoutExpired:
                timed_out = True
                _terminate_pgid(proc.pid, grace_s=2.0, pinned=True)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    proc.wait()
            reader.join(timeout=2.0)
            duration_s = max(0.001, time.monotonic() - t0)
            combined = "".join(chunks)
            if timed_out:
                try:
                    sys.stdout.write(
                        f"[batched-full-suite] timeout after {timeout_s}s duration={duration_s:.2f}s\n"
                    )
                    sys.stdout.flush()
                except OSError:
                    pass
                return "error", duration_s, f"timed out after {timeout_s}s\n{combined}".strip()[-1000:]
            if count_pattern:
                import testing as testing_mod
                counts = testing_mod.parse_counts(count_pattern, combined)
                outcome = testing_mod.outcome_of(proc.returncode or 0, counts, timed_out=False)
            else:
                outcome = "passed" if proc.returncode == 0 else "failed"
            try:
                sys.stdout.write(
                    f"[batched-full-suite] finish outcome={outcome} rc={proc.returncode} duration={duration_s:.2f}s\n"
                )
                sys.stdout.flush()
            except OSError:
                pass
            tail = combined.strip()[-1000:]
            return outcome, duration_s, tail
        except OSError as exc:
            duration_s = max(0.001, time.monotonic() - t0)
            try:
                sys.stdout.write(f"[batched-full-suite] error {type(exc).__name__}: {exc}\n")
                sys.stdout.flush()
            except OSError:
                pass
            return "error", duration_s, str(exc)
        finally:
            if proc is not None and proc.poll() is None and _is_valid_pid(proc.pid):
                _terminate_pgid(proc.pid, grace_s=1.0, pinned=True)
                try:
                    proc.wait(timeout=1.0)
                except (subprocess.TimeoutExpired, OSError):
                    pass
    finally:
        if wt_created:
            subprocess.run(
                ["git", "-C", str(repo_path), "worktree", "remove", "--force", str(wt)],
                capture_output=True, text=True, timeout=30,
            )
        shutil.rmtree(tmp, ignore_errors=True)


_BATCHED_FAIL_LINE_RE = re.compile(r"(?:^|\n)\s*(?:FAIL|ERROR):\s*([^\n]+)")


def _batched_failure_fingerprint(repo_name: str, tail: str) -> str:
    """Stable failure fingerprint from sorted unique FAIL/ERROR test identifiers in `tail`."""
    matches = sorted({" ".join(m.split()) for m in _BATCHED_FAIL_LINE_RE.findall(tail or "") if m.strip()})
    if not matches:
        return f"{repo_name}:generic"
    digest = hashlib.sha256("\n".join(matches).encode("utf-8")).hexdigest()[:12]
    return f"{repo_name}:{digest}"


def _is_auto_review_repo(
    conf: Any,
    repo_name: str,
    repo_path: str | Path | None = None,
) -> bool:
    """True when `repo_name` is configured for automatic review/acceptance (`review_gate == 'auto'`)."""
    if conf is None:
        return False
    effective_path: str | Path = repo_path if repo_path is not None else repo_name
    try:
        configured, aa_policy = delivery_config.resolve_repo_auto_accept_explicit(
            effective_path, conf=conf, name=repo_name,
        )
        if configured:
            return bool(aa_policy.get("enabled"))
    except Exception:  # noqa: BLE001
        pass
    delivery = getattr(conf, "delivery", None) or {}
    repos_cfg = delivery.get("repositories") if isinstance(delivery, dict) else None
    if isinstance(repos_cfg, dict):
        repo_entry = repos_cfg.get(repo_name)
        if isinstance(repo_entry, dict) and "auto_accept" in repo_entry:
            aa_val = repo_entry.get("auto_accept")
            if isinstance(aa_val, bool):
                return aa_val
            if isinstance(aa_val, dict):
                return bool(aa_val.get("enabled"))
    policies = delivery.get("policies") or {} if isinstance(delivery, dict) else {}
    rg_policy = policies.get("review_gate")
    if isinstance(rg_policy, dict):
        return rg_policy.get("default") == "auto"
    if "human_acceptance_before_merge" in policies:
        return policies.get("human_acceptance_before_merge") is False
    return False


def _open_batched_regression_item(
    conf: Any,
    db: Any,
    *,
    repo_name: str,
    repo_path: str | Path | None = None,
    project_slug: str | None = None,
    head_sha: str,
    reason: str,
    outcome: str,
    full_cmd: str,
    tail: str,
    state: dict[str, Any],
    pending_commits: list[str],
    pending_items: list[str],
) -> str | None:
    from types import SimpleNamespace
    import data as data_mod
    import work_items as work_items_mod

    target_db = db
    if target_db is None and conf is not None:
        dp = conf.path_of("data")
        if dp is not None and dp.is_dir():
            target_db = data_mod.Data(dp, no_sync=True)
    if target_db is None:
        return None
    effective_project = project_slug or (conf.project if conf else None)
    q = work_items_mod.WorkItems(
        target_db,
        effective_project,
        None,
        delivery_cfg=conf.delivery if conf else None,
    )
    last_full = (state.get("last_full_sha") or "none")[:8]
    commits_str = ", ".join(c[:8] for c in pending_commits) or "none"
    items_str = ", ".join(pending_items) or "none"
    tail_clipped = (tail or "").strip()[-500:] or "(no output)"
    summary = (
        f"Batched full-suite {outcome} for {repo_name} at {head_sha[:8]} "
        f"(trigger={reason}, since={last_full}). "
        f"Pending commits: {commits_str}. Pending items: {items_str}. "
        f"Command: {full_cmd}. Tail: {tail_clipped}"
    )[:1500]
    fp = _batched_failure_fingerprint(repo_name, tail)
    repro_text = (
        f"Command: {full_cmd}\n"
        f"Commit: {head_sha}\n"
        f"Outcome: {outcome}\n"
        f"Tail:\n{tail_clipped}"
    )[:1500]
    is_auto = _is_auto_review_repo(conf, repo_name, repo_path=repo_path)
    ref_prefix = f"batched-full-suite:{repo_name}:"
    open_statuses = ("intake", "ready", "in_progress", "verifying")
    candidates = [
        item for item in q.all()
        if item.get("status") in open_statuses
        and str(item.get("ref") or "").startswith(ref_prefix)
    ]
    existing = next((c for c in candidates if c.get("batched_fingerprint") == fp), None)
    if existing is None:
        existing = next((c for c in candidates if not c.get("batched_fingerprint")), None)
    if existing is not None:
        item_id = existing["_id"]
        ts = work_items_mod.now()

        def _refresh(item: dict) -> dict:
            item["summary"] = summary
            item["repro"] = {"evidence": repro_text, "by": "autopilot:batched_full_suite", "at": ts}
            item["batched_fingerprint"] = fp
            item["updated_at"] = ts
            return {"id": item["_id"]}

        try:
            q.mutate(item_id, _refresh)
        except (work_items_mod.WorkItemError, data_mod.DataError):
            pass
        if is_auto and existing.get("status") == "intake" and not existing.get("auto_start"):
            try:
                q.decide(SimpleNamespace(
                    id=item_id,
                    decision="accept",
                    priority="P1",
                    auto_start=True,
                    repro=repro_text,
                    reason=f"Auto-accepted batched full-suite regression for {repo_name} ({fp})",
                    by="autopilot:batched_full_suite",
                    due=None,
                    revisit_at=None,
                    waiting_on=None,
                    trigger=None,
                    clear_trigger=False,
                    duplicate_of=None,
                    queue_repro=False,
                    fixed_in=None,
                ))
            except (work_items_mod.WorkItemError, data_mod.DataError):
                pass
        return item_id

    res = q.add(SimpleNamespace(
        source="other",
        ref=f"batched-full-suite:{repo_name}:{fp}:{head_sha[:8]}",
        title=f"[{repo_name}] Batched full-suite regression at {head_sha[:8]} ({reason})",
        summary=summary,
        bucket="work",
        type="bug",
        kind="bug",
        repo=[repo_name],
        priority="P1",
        requester="autopilot",
        assignee=None,
        link=[],
        received_at=None,
        due=None,
        trigger=None,
        by="autopilot:batched_full_suite",
        status="intake",
        visibility="private",
        parent=None,
        channel_origin=None,
        callback=[],
        input_id=None,
        subject_version=None,
        derived_from=[],
        depends_on=[],
        blocks_release=[],
        warns_release=[],
        pre_release=[],
        pre_release_mode=None,
    ))
    item_id = res.get("id")
    if not item_id:
        return None
    ts = work_items_mod.now()

    def _attach_repro(item: dict) -> dict:
        item["repro"] = {"evidence": repro_text, "by": "autopilot:batched_full_suite", "at": ts}
        item["batched_fingerprint"] = fp
        item["updated_at"] = ts
        return {"id": item["_id"]}

    try:
        q.mutate(item_id, _attach_repro)
    except (work_items_mod.WorkItemError, data_mod.DataError):
        pass
    if is_auto:
        added_item = next((i for i in q.all() if i.get("_id") == item_id), None)
        if added_item is None or added_item.get("status") == "intake":
            try:
                q.decide(SimpleNamespace(
                    id=item_id,
                    decision="accept",
                    priority="P1",
                    auto_start=True,
                    repro=repro_text,
                    reason=f"Auto-accepted batched full-suite regression for {repo_name} ({fp})",
                    by="autopilot:batched_full_suite",
                    due=None,
                    revisit_at=None,
                    waiting_on=None,
                    trigger=None,
                    clear_trigger=False,
                    duplicate_of=None,
                    queue_repro=False,
                    fixed_in=None,
                ))
            except (work_items_mod.WorkItemError, data_mod.DataError):
                pass
    return item_id


def _batched_full_suite_dir(sr: Path) -> Path:
    return ap_dir(sr) / "batched-full-suite"


def _batched_full_suite_state_path(sr: Path, safe_repo: str) -> Path:
    return _batched_full_suite_dir(sr) / f"{safe_repo}.json"


def _launch_batched_full_suite_async(
    sr: Path,
    repo_name: str,
    repo_path: Path,
    head_sha: str,
    full_cmd: str,
    timeout_s: int,
    *,
    count_pattern: str | None,
    decision: dict[str, Any],
    state: dict[str, Any],
    now: dt.datetime,
    jobs: int | None = None,
    cfg: dict | None = None,
) -> dict[str, Any]:
    """Spawn a detached batched full-suite worker without holding `tick.lock`."""
    import full_suite_batch

    safe_repo = full_suite_batch.safe_repo_id(repo_name)
    if ap_dir(sr).is_symlink():
        raise OSError(f"refusing symlinked autopilot dir: {ap_dir(sr)}")
    raw_bfs_dir = _batched_full_suite_dir(sr)
    if raw_bfs_dir.is_symlink():
        raise OSError(f"refusing symlinked batched-full-suite dir: {raw_bfs_dir}")
    bfs_dir = _private_dir(raw_bfs_dir)
    if bfs_dir.is_symlink():
        raise OSError(f"refusing symlinked batched-full-suite dir: {bfs_dir}")
    state_path = _batched_full_suite_state_path(sr, safe_repo)
    if state_path.is_symlink():
        raise OSError(f"refusing symlinked batched-full-suite state file: {state_path}")
    raw_logs = ap_dir(sr) / "logs"
    if raw_logs.is_symlink():
        raise OSError(f"refusing symlinked logs dir: {raw_logs}")
    logs = _private_dir(raw_logs)
    raw_maint = ap_dir(sr) / "maintenance"
    if raw_maint.is_symlink():
        raise OSError(f"refusing symlinked maintenance dir: {raw_maint}")
    maint_dir = _private_dir(raw_maint)

    spec_path = maint_dir / f"batched-full-suite-{safe_repo}.spec.json"
    result_path = maint_dir / f"batched-full-suite-{safe_repo}.result.json"
    if result_path.is_symlink():
        raise OSError(f"refusing symlinked batched-full-suite result file: {result_path}")
    log_path = logs / f"batched-full-suite-{safe_repo}.log"
    for stale in (result_path,):
        try:
            if stale.exists() and not stale.is_symlink():
                stale.unlink(missing_ok=True)
        except OSError:
            pass

    started_at = _iso(now)
    spec = {
        "repo_name": repo_name,
        "safe_repo": safe_repo,
        "repo_path": str(repo_path),
        "head_sha": head_sha,
        "full_cmd": full_cmd,
        "timeout_s": int(timeout_s),
        "count_pattern": count_pattern,
        "reason": decision["reason"],
        "started_at": started_at,
        "state_root": str(sr),
        "result_path": str(result_path),
        **({"jobs": jobs} if isinstance(jobs, int) and not isinstance(jobs, bool) and jobs > 0 else {}),
    }
    _write_private_nofollow(spec_path, json.dumps(spec, ensure_ascii=False))
    raw_cmd = [sys.executable, "-B", str(HERE / "autopilot.py"), "--batched-full-suite-worker", str(spec_path)]
    use_qos = True if cfg is None else bool(cfg.get("maintenance_qos", True))
    cmd = _wrap_background_cmd(raw_cmd, pinned=True) if use_qos else raw_cmd
    env = {**os.environ, "LOOME_STATE_ROOT": str(sr), "PYTHONDONTWRITEBYTECODE": "1"}
    log_fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(log_fd, "ab") as log_fh:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            start_new_session=True,
            env=env,
        )
    raw = {
        "kind": "batched-full-suite",
        "repo_name": repo_name,
        "safe_repo": safe_repo,
        "repo_path": str(repo_path),
        "head_sha": head_sha,
        "reason": decision["reason"],
        "full_cmd": full_cmd,
        "started_at": started_at,
        "pid": proc.pid,
        "pgid": proc.pid,
        "pid_started_at": liveness.process_started_at(proc.pid),
        "boot_time": liveness.boot_time(None),
        "spec_path": str(spec_path),
        "result_path": str(result_path),
        "log_path": str(log_path),
        "state_path": str(state_path),
        "last_full_sha": state.get("last_full_sha"),
        "pending_commits": list(decision.get("pending_commits") or []),
        "pending_items": list(decision.get("pending_items") or []),
    }
    try:
        _write_private_nofollow(state_path, json.dumps(raw, ensure_ascii=False))
    except BaseException:
        _terminate_pgid(proc.pid, grace_s=1.0, pinned=True)
        try:
            proc.wait(timeout=1.0)
        except (subprocess.TimeoutExpired, OSError):
            pass
        raise
    _log(sr, "batched_full_suite_launched", repo=repo_name, head=head_sha, pid=proc.pid, reason=decision["reason"])
    return raw


def _run_batched_full_suite_worker(spec_path: str) -> int:
    """Detached worker: run batched full-suite in isolated worktree, write result, wake autopilot."""
    sp = Path(spec_path)
    spec = json.loads(sp.read_text(encoding="utf-8"))
    sr = Path(spec["state_root"])
    safe_repo = str(spec["safe_repo"])
    result_path = Path(spec["result_path"])
    outcome = "error"
    duration_s: float | None = 0.001
    tail = ""

    def _handle_signal(signum: int, _frame: Any) -> None:
        raise InterruptedError(f"received signal {signum}")

    prev_term = signal.getsignal(signal.SIGTERM)
    prev_int = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    try:
        outcome, duration_s, tail = _run_batched_full_suite_cmd(
            Path(spec["repo_path"]),
            spec["head_sha"],
            spec["full_cmd"],
            int(spec["timeout_s"]),
            count_pattern=spec.get("count_pattern"),
            jobs=spec.get("jobs"),
        )
    except Exception as exc:  # noqa: BLE001
        outcome = "error"
        duration_s = 0.001
        tail = f"{type(exc).__name__}: {exc}"
        try:
            sys.stdout.write(f"[batched-full-suite] worker_error {tail}\n")
            sys.stdout.flush()
        except OSError:
            pass
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)
    payload = {
        "repo_name": spec["repo_name"],
        "head_sha": spec["head_sha"],
        "reason": spec["reason"],
        "full_cmd": spec["full_cmd"],
        "started_at": spec.get("started_at"),
        "outcome": outcome,
        "duration_s": duration_s,
        "tail": tail,
        "finished_at": _iso(_utcnow()),
    }
    try:
        _write_private_nofollow(result_path, json.dumps(payload, ensure_ascii=False))
    finally:
        wake.drop(sr, f"batched-full-suite-{safe_repo}")
    return 0 if outcome == "passed" else 1


def _poll_batched_full_suite_workers(
    sr: Path,
    targets_by_name: dict[str, tuple[str, Path, dict, Any]],
    ready_reconcile_db: Any,
    now: dt.datetime,
    summary: dict[str, Any],
    *,
    project_slug: str | None = None,
) -> set[str]:
    """Poll active detached batched full-suite workers; reap finished ones and return live repo names."""
    import full_suite_batch

    bfs_dir = _batched_full_suite_dir(sr)
    live_repos: set[str] = set()
    if bfs_dir.is_symlink() or not bfs_dir.is_dir():
        return live_repos
    boot_now = liveness.boot_time(None)
    for sp in sorted(bfs_dir.glob("*.json")):
        if sp.is_symlink():
            continue
        raw = _read_json_nofollow_dict(sp)
        if not raw:
            continue
        repo_name = str(raw.get("repo_name") or "")
        pid = raw.get("pid")
        valid_pid = pid if _is_valid_pid(pid) else None
        recorded_boot = raw.get("boot_time")
        same_boot = not (recorded_boot and boot_now and recorded_boot != boot_now)
        if valid_pid is not None and same_boot:
            liveness.try_reap_child(valid_pid)
        proc_state = liveness.check_process(
            valid_pid,
            raw.get("pid_started_at"),
            recorded_boot=recorded_boot,
            current_boot=boot_now,
        )
        res_path_str = raw.get("result_path")
        res_path = Path(res_path_str) if isinstance(res_path_str, str) and res_path_str else None
        has_result = res_path is not None and res_path.is_file() and not res_path.is_symlink()
        if proc_state == "live" and has_result:
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                if valid_pid is not None and same_boot:
                    liveness.try_reap_child(valid_pid)
                proc_state = liveness.check_process(
                    valid_pid,
                    raw.get("pid_started_at"),
                    recorded_boot=recorded_boot,
                    current_boot=boot_now,
                )
                if proc_state == "exited":
                    break
                time.sleep(0.05)
            if proc_state != "exited":
                safe_repo = str(raw.get("safe_repo") or full_suite_batch.safe_repo_id(repo_name or "repo"))
                wake.drop(sr, f"batched-full-suite-{safe_repo}")
        if proc_state != "exited":
            if repo_name:
                live_repos.add(repo_name)
                summary["repos"][repo_name] = {"action": "running", "head": raw.get("head_sha"), "pid": pid}
                summary["skipped"].append({"repo": repo_name, "reason": "worker_running"})
            continue

        result = _read_json_dict_maintenance(sr, raw.get("result_path"))
        head_sha = str((result or {}).get("head_sha") or raw.get("head_sha") or "")
        reason = str((result or {}).get("reason") or raw.get("reason") or "drain")
        full_cmd = str((result or {}).get("full_cmd") or raw.get("full_cmd") or "")
        started_dt = _parse_iso_utc((result or {}).get("started_at") or raw.get("started_at"))
        if result is not None:
            outcome = str(result.get("outcome") or "error")
            duration_s = result.get("duration_s")
            tail = str(result.get("tail") or "")
        else:
            outcome = "error"
            duration_s = None
            tail = f"batched full-suite worker exited without writing result (pid {pid}, log: {raw.get('log_path') or ''})"

        for p_str in (str(sp), raw.get("result_path"), raw.get("spec_path")):
            if isinstance(p_str, str) and p_str:
                p = Path(p_str)
                try:
                    if not p.is_symlink() and (_inside_maintenance_dir(sr, p_str) or p.parent.resolve() == bfs_dir.resolve()):
                        p.unlink(missing_ok=True)
                except OSError:
                    pass

        if not repo_name:
            continue
        full_suite_batch.record_full_result(
            sr,
            repo_name,
            head_sha or None,
            duration_s=duration_s,
            outcome=outcome,
            started_at=started_dt,
            now=now,
        )
        entry: dict[str, Any] = {
            "action": "run",
            "reason": reason,
            "head": head_sha,
            "outcome": outcome,
            "duration_s": duration_s,
        }
        if outcome == "passed":
            summary["ran"].append({"repo": repo_name, "head": head_sha, "reason": reason, "duration_s": duration_s})
        else:
            target_info = targets_by_name.get(repo_name)
            repo_conf = target_info[3] if target_info is not None else None
            target_repo_path = target_info[1] if target_info is not None else None
            wi_id = _open_batched_regression_item(
                repo_conf,
                ready_reconcile_db,
                repo_name=repo_name,
                repo_path=target_repo_path,
                project_slug=project_slug,
                head_sha=head_sha,
                reason=reason,
                outcome=outcome,
                full_cmd=full_cmd,
                tail=tail,
                state={"last_full_sha": raw.get("last_full_sha")},
                pending_commits=list(raw.get("pending_commits") or []),
                pending_items=list(raw.get("pending_items") or []),
            )
            if wi_id:
                entry["work_item"] = wi_id
            summary["failed"].append({
                "repo": repo_name,
                "head": head_sha,
                "reason": reason,
                "outcome": outcome,
                **({"work_item": wi_id} if wi_id else {}),
            })
        summary["repos"][repo_name] = entry
    return live_repos


def _batched_full_suite_phase(
    sr: Path,
    cfg: dict,
    store: RunStore,
    now: dt.datetime,
    out: dict,
    *,
    admit: bool = True,
    resolve_repo: Callable[[str], Path | None] | None = None,
    project_root: Path | str | Callable[[], Path | str | None] | None = None,
    available_repos: Callable[[], list[dict]] | None = None,
    ready_reconcile_db: Any = None,
    runner: Callable[..., dict | None] | None = None,
) -> None:
    del available_repos  # kept in signature for caller compatibility
    if not admit:
        return
    enabled, interval_s = _periodic_cfg(cfg, "batched_full_suite", 300)
    if not enabled:
        return
    import full_suite_batch

    raw_proj = project_root() if callable(project_root) else project_root
    proj_root = Path(raw_proj) if raw_proj else None
    host_project: str | None = None
    if proj_root is not None and proj_root.is_dir():
        try:
            host_project = delivery_config.load(cwd=proj_root, ignore_env=True).project
        except delivery_config.ConfigError:
            host_project = None

    targets = _batched_full_suite_repos(resolve_repo, project_root)
    targets_by_name = {entry[0]: entry for entry in targets}
    summary: dict[str, Any] = {"repos": {}, "ran": [], "skipped": [], "failed": []}
    live_repos = _poll_batched_full_suite_workers(
        sr, targets_by_name, ready_reconcile_db, now, summary, project_slug=host_project
    )
    _refresh_out_budget(out, full_suite_count=len(live_repos))
    due = _periodic_due(sr, "batched_full_suite", interval_s, now)
    if due and _is_heavy_throttle(out.get("admission")):
        summary["deferred"] = True
        summary["reason"] = "deferred_throttled"
        _log(sr, "batched_full_suite_deferred", reason="deferred_throttled")
        out["batched_full_suite"] = summary
        return
    if not due and not summary["ran"] and not summary["failed"]:
        return

    if due:
        for repo_name, repo_path, rc, repo_conf in targets:
            if repo_name in live_repos:
                continue
            head_sha = _read_clean_repo_head(repo_path)
            if not head_sha:
                summary["repos"][repo_name] = {"action": "skip", "reason": "dirty_or_unreadable"}
                summary["skipped"].append({"repo": repo_name, "reason": "dirty_or_unreadable"})
                continue
            state = full_suite_batch.load_state(sr, repo_name)
            if head_sha != state.get("last_full_sha") and head_sha not in (state.get("pending_commits") or []):
                state = full_suite_batch.record_change(sr, repo_name, head_sha, now=now)
            active_count = _active_runs_for_repo(sr, store, repo_name, repo_path, now)
            decision = full_suite_batch.should_run_full_suite(
                rc, state, current_head=head_sha, active_runs_for_repo=active_count, now=now,
            )
            if not decision["run"]:
                summary["repos"][repo_name] = {"action": "skip", "reason": decision["reason"], "head": head_sha}
                summary["skipped"].append({"repo": repo_name, "reason": decision["reason"]})
                continue
            budget_now = out.get("budget")
            if isinstance(budget_now, dict):
                idle_slot = int(budget_now.get("used") or 0) == 0 and int(budget_now.get("full_suite") or 0) == 0
                if not idle_slot and int(budget_now.get("available") or 0) < WEIGHT_FULL_SUITE:
                    summary["repos"][repo_name] = {"action": "skip", "reason": "deferred_budget", "head": head_sha}
                    summary["skipped"].append({"repo": repo_name, "reason": "deferred_budget"})
                    continue

            full_cmd = str((rc.get("commands") or {}).get("full") or "")
            timeout_s = int(decision["timings"]["full_timeout_s"])
            count_pattern = rc.get("count") if isinstance(rc.get("count"), str) else None
            if runner is not None:
                res = runner(
                    repo_name=repo_name,
                    repo_path=repo_path,
                    head_sha=head_sha,
                    cmd=full_cmd,
                    timeout_s=timeout_s,
                    decision=decision,
                ) or {}
                outcome = str(res.get("outcome") or ("passed" if res.get("ok") else "failed"))
                duration_s = res.get("duration_s")
                tail = str(res.get("tail") or res.get("detail") or "")
                full_suite_batch.record_full_result(
                    sr, repo_name, head_sha, duration_s=duration_s, outcome=outcome, started_at=now, now=now,
                )
                entry: dict[str, Any] = {
                    "action": "run",
                    "reason": decision["reason"],
                    "head": head_sha,
                    "outcome": outcome,
                    "duration_s": duration_s,
                }
                if outcome == "passed":
                    summary["ran"].append({"repo": repo_name, "head": head_sha, "reason": decision["reason"], "duration_s": duration_s})
                else:
                    wi_id = _open_batched_regression_item(
                        repo_conf,
                        ready_reconcile_db,
                        repo_name=repo_name,
                        repo_path=repo_path,
                        project_slug=host_project,
                        head_sha=head_sha,
                        reason=decision["reason"],
                        outcome=outcome,
                        full_cmd=full_cmd,
                        tail=tail,
                        state=state,
                        pending_commits=decision["pending_commits"],
                        pending_items=decision["pending_items"],
                    )
                    if wi_id:
                        entry["work_item"] = wi_id
                    summary["failed"].append({
                        "repo": repo_name,
                        "head": head_sha,
                        "reason": decision["reason"],
                        "outcome": outcome,
                        **({"work_item": wi_id} if wi_id else {}),
                    })
                summary["repos"][repo_name] = entry
            else:
                jobs_cfg = (decision.get("timings") or {}).get("jobs")
                jobs = jobs_cfg if isinstance(jobs_cfg, int) and not isinstance(jobs_cfg, bool) and jobs_cfg > 0 else None
                launched = _launch_batched_full_suite_async(
                    sr,
                    repo_name,
                    repo_path,
                    head_sha,
                    full_cmd,
                    timeout_s,
                    count_pattern=count_pattern,
                    decision=decision,
                    state=state,
                    now=now,
                    jobs=jobs,
                    cfg=cfg,
                )
                _refresh_out_budget(out, full_suite_delta=1)
                summary["repos"][repo_name] = {
                    "action": "launched",
                    "reason": decision["reason"],
                    "head": head_sha,
                    "pid": launched["pid"],
                }
        _record_periodic(sr, "batched_full_suite", now, summary)

    out["batched_full_suite"] = summary


def _evolve_phase(
    sr: Path,
    store: RunStore,
    cfg: dict,
    decision: Any,
    now: dt.datetime,
    out: dict,
    db: Any = None,
) -> None:
    """Run low-priority evolve evidence collection and proposer brief when due (idle-only by default)."""
    enabled, interval_s = _periodic_cfg(cfg, "evolve", evolve_mod.DEFAULT_INTERVAL_S)
    if not enabled or not _periodic_due(sr, "evolve", interval_s, now):
        return
    if _is_heavy_throttle(out.get("admission"), decision=decision):
        out["evolve"] = {"skipped": True, "reason": "deferred_throttled"}
        _log(sr, "evolve_deferred", reason="deferred_throttled")
        return
    section = cfg.get("evolve") if isinstance(cfg.get("evolve"), dict) else {}
    idle_only = bool(section.get("idle_only", True))
    if idle_only:
        if decision is None or not decision.admit:
            return
        if out.get("started") or _rows(store, "running") or _rows(store, "queued"):
            return
    res = evolve_mod.propose(sr, db=db, now=now)
    summary = {
        "priority": "P3",
        "generated_at": res.get("generated_at"),
        "bundle_dir": res.get("bundle_dir"),
        "candidates": len(res.get("candidates") or []),
        "suppressed_filtered": int(res.get("suppressed_filtered") or 0),
    }
    _record_periodic(sr, "evolve", now, summary)
    out["evolve"] = summary


def _escalate_tick_error(sr: Path, phase: str, exc: Exception, *, out: dict | None = None,
                         now: dt.datetime | None = None) -> None:
    """SQLite-independent direct JSONL HITL escalation when the tick itself (e.g. RunStore) fails."""
    cur = now or _utcnow()
    detail = f"{type(exc).__name__}: {exc}"
    try:
        rec = failure_triage.upsert_failure(
            sr,
            source="tick_error",
            primary_id=phase,
            episode=_iso(cur)[:10],
            code=type(exc).__name__,
            error_code=phase,
            error_detail=detail,
            failure_trace=[f"tick phase {phase} raised {detail}"],
            now=cur,
        )
        item = failure_triage.open_escalation_hitl(
            sr,
            rec,
            reason=f"Autopilot {phase} failed: {detail}",
            urgency="blocking" if phase == "run_store" else "normal",
            now=cur,
        )
        if out is not None and isinstance(out.get("failure_hitl_opened"), list):
            if item["id"] not in out["failure_hitl_opened"]:
                out["failure_hitl_opened"].append(item["id"])
    except Exception as inner:  # noqa: BLE001 - best effort; never mask tick errors
        _log(sr, "escalate_tick_error_failed", phase=phase, error=f"{type(inner).__name__}: {inner}")


def _failure_bypass_reason(sr: Path, rec: dict, cfg: dict) -> str | None:
    """Return a bypass reason string when `rec` must escalate straight to HITL without auto-replan."""
    if rec.get("source") == "tick_error" or rec.get("error_code") in failure_triage.HARD_GATE_ERROR_CODES:
        return f"hard_gate:{rec.get('error_code') or rec.get('source')}"
    meta = rec.get("meta") if isinstance(rec.get("meta"), dict) else {}
    if meta.get("post_merge_sha") or meta.get("applied_sha"):
        return "post_merge_sha"
    wi = rec.get("work_item") or rec.get("checkpoint_ref")
    if wi:
        try:
            iss = stops.load_issues(sr).get(wi)
            if isinstance(iss, dict) and iss.get("paused"):
                return "paused"
            if stops.open_items_for(sr, iss or wi):
                return "open_hitl"
        except Exception:  # noqa: BLE001
            pass
    max_replans = min(failure_triage.MAX_REPLANS_CEILING, max(0, int(rec.get("max_replans", cfg.get("max_replans", 2)))))
    if int(rec.get("replan_count") or 0) >= max_replans and rec.get("source") != "repro_not_reproduced":
        return "replan_cap"
    max_diag = min(failure_triage.MAX_DIAGNOSE_ATTEMPTS_CEILING,
                   max(1, int(rec.get("max_diagnose_attempts", cfg.get("max_diagnose_attempts", 1)))))
    if int(rec.get("diagnose_attempts") or 0) >= max_diag:
        return "diagnose_attempts_cap"
    return None


def _sweep_unhandled_failures(
    sr: Path,
    store: RunStore,
    cfg: dict,
    out: dict,
    now: dt.datetime,
    intake_prep_pending: Callable[[], list[dict]] | None = None,
) -> None:
    """Ensure zero unhandled work-item failures exist without active triage or an open HITL item."""
    max_replans = int(cfg.get("max_replans", 2))
    max_diag = int(cfg.get("max_diagnose_attempts", 1))
    all_hitl = hitl.list_items(sr, status=None)
    open_by_run = {
        (i.get("origin") or {}).get("run_id")
        for i in all_hitl
        if i.get("status") == "open" and (i.get("origin") or {}).get("run_id")
    }
    try:
        open_ops_by_run = {
            (r.get("binding") or {}).get("run_id")
            for r in hitl.list_ops_recovery(sr, status="open")
            if (r.get("binding") or {}).get("run_id")
        }
    except Exception:  # noqa: BLE001
        open_ops_by_run = set()
    closed_h6_runs = {
        (i.get("origin") or {}).get("run_id")
        for i in all_hitl
        if i.get("status") == "closed" and i.get("gate") == "H6" and (i.get("origin") or {}).get("run_id")
    }
    open_pool_refs = {
        (i.get("origin") or {}).get("ref")
        for i in all_hitl
        if i.get("status") == "open" and (i.get("origin") or {}).get("record_kind") == "environment"
    }
    triage_by_key = {f["failure_key"]: f for f in failure_triage.list_failures(sr, include_resolved=True)}

    def _record_candidate(*, reopen_replanning: bool = False, **kw: Any) -> dict | None:
        fkey = failure_triage.build_failure_key(
            kw["source"], kw.get("primary_id", ""), episode=kw.get("episode", ""), code=kw.get("code", ""),
        )
        existing = triage_by_key.get(fkey)
        if existing is not None:
            st = existing.get("state")
            if st in ("diagnosing", "split", "resolved"):
                return None
            if st == "replanning" and not reopen_replanning:
                return None
            if existing.get("hitl_id"):
                return None
        rec = failure_triage.upsert_failure(
            sr,
            failure_key=fkey,
            max_replans=max_replans,
            max_diagnose_attempts=max_diag,
            reopen_replanning=reopen_replanning,
            now=now,
            **kw,
        )
        triage_by_key[fkey] = rec
        out["failures_swept"].append({"failure_key": fkey, "source": rec["source"], "work_item": rec.get("work_item")})
        return rec

    # 1. Interactive Stop stall queue markers (`data/stops/stalls/*.json`)
    for stall in stops.list_stalls(sr):
        ref = stall["ref"]
        cp = stops.read_checkpoint(sr, ref, fail_open=True) or {}
        if cp.get("state") == "resolved":
            stops.remove_stall(sr, ref)
            continue
        _record_candidate(
            reopen_replanning=True,
            source="stop_stall",
            primary_id=ref,
            episode=str(cp.get("progress_fingerprint") or stall.get("updated_at") or ""),
            code=str(stall.get("stall_reason") or "stall"),
            work_item=ref,
            checkpoint_ref=ref,
            error_code=stall.get("stall_reason") or "stall",
            error_detail=cp.get("summary") or f"Stop escalation ({stall.get('stall_reason')})",
            failure_trace=list(cp.get("failure_trace") or [f"stall: {stall.get('stall_reason')}"]),
            meta={"repos": [], "worktree": ((cp.get("git") or {}).get("worktree") if isinstance(cp.get("git"), dict) else None)},
        )

    # 2. work_item-backed runs in `failed` or unhandled `manual`
    for status in ("failed", "manual"):
        for row in _rows(store, status):
            wi_ref = row.get("work_item_ref")
            if not wi_ref:
                continue
            sa = _sa(row)
            ap = _ap(sa)
            if ap.get("diagnose"):
                continue  # never recursively diagnose a diagnostician run
            if ap.get("custody") in ("abandoned", "released", "stopped"):
                continue
            if ap.get("repro") or ap.get("prep") or ap.get("repro_done") or ap.get("prep_done") or ap.get("repro_superseded") or ap.get("prep_superseded"):
                continue
            save_reason = (ap.get("save") or {}).get("reason")
            if ap.get("cleaned") or ap.get("hitl_suppressed") or save_reason == "keep_chosen":
                continue
            if status == "manual" and save_reason != "save_failed" and row["run_id"] in closed_h6_runs:
                continue
            if row["run_id"] in open_by_run:
                continue
            if status == "manual" and save_reason != "save_failed" and row["run_id"] in open_ops_by_run:
                continue
            code = str(row.get("error_code") or status)
            if status == "manual" and code in run_outcome.CONFIG_ERRORS and row.get("pool"):
                if f"pool:{row['pool']}|{code}" in open_pool_refs:
                    continue
            if status == "manual" and save_reason == "save_failed":
                code = "save_failed"
            src = "run_failed" if status == "failed" else "run_manual"
            repos = list((ap.get("item") or {}).get("repos") or [])
            _record_candidate(
                reopen_replanning=True,
                source=src,
                primary_id=row["run_id"],
                episode=str(ap.get("nonce") or row.get("attempts") or "0"),
                code=code,
                work_item=wi_ref,
                run_id=row["run_id"],
                error_code=code,
                error_detail=row.get("error_detail") or code,
                failure_trace=[f"run {row['run_id']} status={status} code={code}"],
                meta={"worktree": row.get("worktree"), "branch": row.get("branch"), "pool": row.get("pool"), "repos": repos},
            )

    # 3. Prep attempts that vanished or stayed failed without `prep_done` (or corrupt prep-attempts.json)
    prep_attempts = _load_prep_attempts(sr)
    if prep_attempts is None:
        rec = _record_candidate(
            source="prep_failed",
            primary_id="prep-attempts",
            episode="unreadable",
            code="attempts_unreadable",
            error_code="attempts_unreadable",
            error_detail=f"{_prep_attempts_path(sr)} is unreadable",
            failure_trace=["prep-attempts.json unreadable"],
        )
        if rec is not None and rec.get("state") == "pending":
            item = failure_triage.open_escalation_hitl(
                sr, rec, reason="prep-attempts.json is unreadable; manual check required.", now=now,
            )
            key = "ops_recovery_opened" if item.get("channel") == "ops_recovery" else "failure_hitl_opened"
            bucket = out.setdefault(key, [])
            if item["id"] not in bucket:
                bucket.append(item["id"])
    elif isinstance(prep_attempts, dict):
        for iid, pa in prep_attempts.items():
            if not isinstance(pa, dict) or not pa.get("run_id"):
                continue
            r = store.get_run(pa["run_id"])
            if r is not None and r.get("status") != "failed":
                continue
            if r is not None and (_ap(_sa(r)).get("prep_done") or _ap(_sa(r)).get("prep_superseded")):
                continue
            if r is None and intake_prep_pending is not None:
                try:
                    if not any(i.get("id") == iid for i in (intake_prep_pending() or [])):
                        continue
                except Exception:  # noqa: BLE001
                    pass
            elif r is None:
                continue
            _record_candidate(
                reopen_replanning=True,
                source="prep_failed",
                primary_id=iid,
                episode=str(pa.get("basis") or pa["run_id"]),
                code="prep_run_failed" if r is not None else "prep_run_missing",
                work_item=iid,
                run_id=pa["run_id"],
                error_code="prep_run_failed" if r is not None else "prep_run_missing",
                error_detail=f"prep run {pa['run_id']} ended failed or vanished",
                failure_trace=[f"prep {pa['run_id']} for {iid} failed or vanished"],
                meta={"basis": str(pa.get("basis") or "")},
            )

    # 4. Repro corrupt attempts file or `failed` repro rows
    repro_attempts = _load_attempts(sr)
    if repro_attempts is None:
        rec = _record_candidate(
            source="repro_failed",
            primary_id="repro-attempts",
            episode="unreadable",
            code="attempts_unreadable",
            error_code="attempts_unreadable",
            error_detail=f"{_attempts_path(sr)} is unreadable",
            failure_trace=["repro-attempts.json unreadable"],
        )
        if rec is not None and rec.get("state") == "pending":
            item = failure_triage.open_escalation_hitl(
                sr, rec, reason="repro-attempts.json is unreadable; manual check required.", now=now,
            )
            key = "ops_recovery_opened" if item.get("channel") == "ops_recovery" else "failure_hitl_opened"
            bucket = out.setdefault(key, [])
            if item["id"] not in bucket:
                bucket.append(item["id"])
    for row in _rows(store, "failed"):
        sa = _sa(row)
        ap = _ap(sa)
        if ap.get("repro") and not ap.get("repro_done") and not ap.get("repro_superseded") and row["run_id"] not in open_by_run:
            item_meta = ap["repro"]
            _record_candidate(
                reopen_replanning=True,
                source="repro_failed",
                primary_id=item_meta.get("id") or row["run_id"],
                episode=row["run_id"],
                code=str(row.get("error_code") or "failed"),
                work_item=item_meta.get("id"),
                run_id=row["run_id"],
                error_code=str(row.get("error_code") or "failed"),
                error_detail=row.get("error_detail") or row.get("error_code") or "repro run failed",
                failure_trace=[f"repro {row['run_id']} failed ({row.get('error_code') or 'failed'})"],
                meta={"ref": item_meta.get("alias") or item_meta.get("id"), "repos": list(item_meta.get("repos") or [])},
            )


def _set_repro_option_a_settled(store: RunStore, rec: dict, verdict: str) -> None:
    """Record Option A outcome (`hitl`, `replan`, or `confirmed`) on a repro run so `_settle_repro` never auto-declines it."""
    if rec.get("source") not in ("repro_not_reproduced", "repro_failed") or not rec.get("run_id"):
        return
    src_row = store.get_run(rec["run_id"])
    if src_row is None:
        return
    s_sa = _sa(src_row)
    s_ap = _ap(s_sa)
    s_ap.pop("repro_option_a_pending", None)
    s_ap["repro_option_a_settled"] = verdict
    if verdict == "replan":
        s_ap["repro_superseded"] = True
    store.set_fields(src_row["run_id"], start_args=s_sa)


def _set_prep_settled(store: RunStore | None, rec: dict, verdict: str) -> None:
    """Mark a failed prep run as `prep_superseded` once settled by replan/split/HITL so it is not re-swept."""
    if store is None or rec.get("source") != "prep_failed" or not rec.get("run_id"):
        return
    src_row = store.get_run(rec["run_id"])
    if src_row is None:
        return
    s_sa = _sa(src_row)
    s_ap = _ap(s_sa)
    s_ap["prep_superseded"] = True
    s_ap["prep_triage_settled"] = verdict
    store.set_fields(src_row["run_id"], start_args=s_sa)


def _triage_suppress_reason(rec: dict) -> str | None:
    """Return a suppression reason when a triage failure must never open a human escalation HITL card."""
    source = str(rec.get("source") or "")
    code = str(rec.get("error_code") or "")
    if source == "repro_not_reproduced" or code == "not_reproduced":
        return "not_reproduced_no_escalation"
    if source == "prep_failed" and code in _PREP_TRANSIENT_INTERNAL_CODES:
        return f"transient_internal:{code}"
    return None


def _open_or_suppress_escalation(
    sr: Path,
    rec: dict,
    *,
    reason: str,
    out: dict,
    now: dt.datetime,
    store: RunStore | None = None,
    notify_ctx: dict | None = None,
    question: str | None = None,
    options: list[str] | None = None,
    recommended: str | None = None,
    diagnosis: dict | None = None,
    intake_repro: Callable[[str, dict], Any] | None = None,
) -> dict | None:
    """Open a failure escalation HITL card unless the failure is suppressed/auto-retried."""
    has_diag_question = bool(isinstance(question, str) and question.strip())
    explicit_diag_hitl = bool(
        isinstance(diagnosis, dict)
        and diagnosis.get("action") == "hitl"
        and not diagnosis.get("rail_reason")
    )
    suppress = None if (has_diag_question or explicit_diag_hitl) else _triage_suppress_reason(rec)
    src_row = store.get_run(rec["run_id"]) if (store is not None and rec.get("run_id")) else None
    src_ap = _ap(_sa(src_row)) if src_row is not None else {}
    if not suppress and not has_diag_question and not explicit_diag_hitl:
        err_code = str(rec.get("error_code") or "")
        is_hard = bool(
            err_code in failure_triage.HARD_GATE_ERROR_CODES
            or (rec.get("meta") or {}).get("post_merge_sha")
        )
        src_targets = _h4_target_entries(src_row, src_ap) if src_row is not None else None
        allow, block_reason = pre_hitl_guard(
            sr, store, row=src_row, work_item_id=rec.get("work_item"),
            created_at=rec.get("created_at"),
            repo=src_ap.get("repo"),
            branch=(src_row or {}).get("branch") or src_ap.get("branch"),
            base=src_ap.get("base"),
            base_branch=src_ap.get("base_branch"),
            repos=src_targets or None,
            code=err_code or None,
            outcome=src_ap.get("outcome"),
            hard_gate=is_hard,
        )
        if not allow:
            suppress = f"pre_hitl_guard:{block_reason}"
    if suppress:
        is_repro_nr = (
            rec.get("source") == "repro_not_reproduced"
            or str(rec.get("error_code") or "") == "not_reproduced"
        )
        repro_settled_ok = not is_repro_nr
        if is_repro_nr:
            if intake_repro is not None and rec.get("work_item"):
                repro_res = (
                    (rec.get("meta") or {}).get("repro_result")
                    or src_ap.get("repro_outcome")
                    or {"outcome": "not_reproduced", "evidence": rec.get("error_detail") or ""}
                )
                if isinstance(repro_res, dict):
                    try:
                        res = intake_repro(rec["work_item"], repro_res) or {}
                        _repro_out(out, rec.get("run_id") or "", rec["work_item"], repro_res, res)
                        repro_settled_ok = True
                    except Exception as exc:  # noqa: BLE001 - leave for _settle_repro retry on next tick
                        out.setdefault("warnings", []).append(
                            f"{rec.get('run_id') or rec.get('failure_key')}: recording suppressed repro result "
                            f"for {rec['work_item']} failed: {type(exc).__name__}: {exc}"
                        )
            if not repro_settled_ok and store is not None and src_row is not None:
                s_sa = _sa(src_row)
                if _ap(s_sa).pop("repro_option_a_pending", None) is not None:
                    store.set_fields(src_row["run_id"], start_args=s_sa)
        if store is not None:
            if repro_settled_ok:
                _set_repro_option_a_settled(store, rec, "suppressed")
            _set_prep_settled(store, rec, "suppressed")
        if (
            rec.get("source") == "prep_failed"
            and rec.get("work_item")
            and suppress.startswith("transient_internal:")
        ):
            attempts = _load_prep_attempts(sr)
            if isinstance(attempts, dict) and rec["work_item"] in attempts:
                attempts.pop(rec["work_item"], None)
                _write_private(_prep_attempts_path(sr), json.dumps(attempts))
        fkey = rec.get("failure_key")
        if fkey and failure_triage.load_failure(sr, fkey, fail_open=True) is not None:
            trace_note = f"suppressed HITL escalation ({suppress}): {reason}"
            if is_repro_nr and not repro_settled_ok:
                trace_note += " (repro settlement deferred to _settle_repro)"
            failure_triage.update_failure(
                sr, fkey, state="resolved",
                append_trace=[trace_note],
                now=now,
            )
        try:
            hitl.record_ops_recovery(
                sr,
                code=str(rec.get("error_code") or suppress),
                title=f"Ops recovery ({suppress}) for {rec.get('work_item') or rec.get('run_id') or fkey}",
                detail=reason,
                source=str(rec.get("source") or "failure_triage"),
                action="auto_retry" if "transient" in suppress else "suppressed",
                work_item_id=rec.get("work_item"),
                run_id=rec.get("run_id"),
                now=now,
            )
        except Exception:  # noqa: BLE001
            pass
        _log(sr, "failure_escalation_suppressed", failure_key=fkey, reason=suppress,
             work_item=rec.get("work_item"), error_code=rec.get("error_code"))
        return None
    try:
        item = failure_triage.open_escalation_hitl(
            sr, rec,
            reason=reason,
            question=question,
            options=options,
            recommended=recommended,
            diagnosis=diagnosis,
            notify_ctx=notify_ctx,
            now=now,
        )
    except hitl.HitlError as exc:
        if exc.code != "admission_denied":
            raise
        fkey = rec.get("failure_key")
        if fkey and failure_triage.load_failure(sr, fkey, fail_open=True) is not None:
            failure_triage.update_failure(
                sr, fkey, state="resolved",
                append_trace=[f"layer1 admission_denied ({rec.get('error_code')}): {reason}"],
                now=now,
            )
        try:
            hitl.record_ops_recovery(
                sr,
                code=str(rec.get("error_code") or "admission_denied"),
                title=f"Ops recovery (admission_denied) for {rec.get('work_item') or rec.get('run_id') or fkey}",
                detail=reason,
                source=str(rec.get("source") or "failure_triage"),
                action="suppressed",
                work_item_id=rec.get("work_item"),
                run_id=rec.get("run_id"),
                now=now,
            )
        except Exception:  # noqa: BLE001
            pass
        _log(sr, "failure_escalation_suppressed", failure_key=fkey, reason="layer1:admission_denied",
             work_item=rec.get("work_item"), error_code=rec.get("error_code"))
        return None
    if item.get("channel") == "ops_recovery":
        is_repro_nr = rec.get("source") == "repro_not_reproduced"
        is_explicit_diag_hitl = isinstance(diagnosis, dict) and diagnosis.get("action") == "hitl"
        repro_settled_ok = False
        if is_repro_nr and not is_explicit_diag_hitl and src_ap.get("repro_option_a_pending"):
            repro_res = (rec.get("meta") or {}).get("repro_result") or src_ap.get("repro_outcome")
            if intake_repro is not None and isinstance(repro_res, dict) and rec.get("work_item"):
                try:
                    res = intake_repro(rec["work_item"], repro_res) or {}
                    _repro_out(out, rec.get("run_id") or "", rec["work_item"], repro_res, res)
                    repro_settled_ok = True
                except Exception as exc:  # noqa: BLE001 - leave for _settle_repro retry on next tick
                    out.setdefault("warnings", []).append(
                        f"{rec.get('run_id') or rec.get('failure_key')}: recording ops_recovery repro result "
                        f"for {rec['work_item']} failed: {type(exc).__name__}: {exc}"
                    )
            if not repro_settled_ok and store is not None and src_row is not None:
                s_sa = _sa(src_row)
                if _ap(s_sa).pop("repro_option_a_pending", None) is not None:
                    store.set_fields(src_row["run_id"], start_args=s_sa)
        if store is not None:
            if not is_repro_nr or is_explicit_diag_hitl or repro_settled_ok:
                _set_repro_option_a_settled(store, rec, "suppressed")
            _set_prep_settled(store, rec, "suppressed")
        out.setdefault("ops_recovery_opened", [])
        if item["id"] not in out["ops_recovery_opened"]:
            out["ops_recovery_opened"].append(item["id"])
        return item
    if store is not None:
        _set_repro_option_a_settled(store, rec, "hitl")
        _set_prep_settled(store, rec, "hitl")
    if item["id"] not in out["failure_hitl_opened"]:
        out["failure_hitl_opened"].append(item["id"])
    return item


def _advance_diagnose_wait_cap(
    sr: Path,
    cfg: dict,
    out: dict,
    now: dt.datetime,
    store: RunStore | None = None,
    notify_ctx: dict | None = None,
    *,
    reason_prefix: str = "admission_closed",
    intake_repro: Callable[[str, dict], Any] | None = None,
) -> None:
    """Increment `wait_ticks` on pending triage records and escalate to HITL once wait cap is reached."""
    wait_cap = max(1, int(cfg.get("diagnose_wait_cap_ticks", 3)))
    for rec in failure_triage.list_failures(sr, states=("pending",)):
        try:
            bypass = _failure_bypass_reason(sr, rec, cfg)
            if bypass:
                _open_or_suppress_escalation(
                    sr, rec,
                    reason=f"Escalated directly ({bypass}): {rec.get('error_detail') or rec.get('error_code')}",
                    out=out, now=now, store=store, notify_ctx=notify_ctx, intake_repro=intake_repro,
                )
                continue
            wt = int(rec.get("wait_ticks") or 0) + 1
            if wt >= wait_cap:
                _open_or_suppress_escalation(
                    sr, rec,
                    reason=f"Diagnostician wait cap ({wt}/{wait_cap} ticks, {reason_prefix}) exceeded",
                    out=out, now=now, store=store, notify_ctx=notify_ctx, intake_repro=intake_repro,
                )
            else:
                failure_triage.update_failure(sr, rec["failure_key"], wait_ticks=wt, now=now)
        except Exception as exc:  # noqa: BLE001
            _open_or_suppress_escalation(
                sr, rec, reason=f"Wait-cap fallback error: {type(exc).__name__}: {exc}",
                out=out, now=now, store=store, notify_ctx=notify_ctx, intake_repro=intake_repro,
            )


def _active_diagnose_count(store: RunStore) -> int:
    return sum(
        1
        for status in ("queued", "running", "waiting", "interrupted")
        for row in _rows(store, status)
        if _ap(_sa(row)).get("diagnose") and not _ap(_sa(row)).get("diagnose_done")
    )


def _diagnose_cwd(c: _Ctx, rec: dict) -> tuple[Path, bool]:
    """Return `(cwd, cleanup_cwd)` for a read-only diagnostician run, preferring any live worktree."""
    meta = rec.get("meta") if isinstance(rec.get("meta"), dict) else {}
    wt_candidates: list[str] = []
    if isinstance(meta.get("worktree"), str) and meta["worktree"].strip():
        wt_candidates.append(meta["worktree"])
    if rec.get("run_id"):
        src_row = c.store.get_run(rec["run_id"])
        if src_row and isinstance(src_row.get("worktree"), str) and src_row["worktree"].strip():
            wt_candidates.append(src_row["worktree"])
    for wt in wt_candidates:
        try:
            p = Path(wt).expanduser()
            if p.is_dir():
                return p, False
        except OSError:
            pass
    repos = [r for r in (meta.get("repos") or []) if isinstance(r, str) and r.strip()]
    if len(repos) == 1 and c.resolve_repo is not None:
        resolved = c.resolve_repo(repos[0])
        if resolved is not None and resolved.is_dir():
            return resolved, False
    d = _private_dir(ap_dir(c.sr) / "diagnose" / failure_triage.safe_failure_key(rec["failure_key"]))
    return d, True


def _load_work_item_context(c: _Ctx, rec: dict) -> dict | None:
    """Gather work-item title/type/status/summary/acceptance for `build_diagnose_prompt`."""
    wi = rec.get("work_item") or rec.get("checkpoint_ref")
    if rec.get("run_id"):
        src_row = c.store.get_run(rec["run_id"])
        if src_row is not None:
            src_ap = _ap(_sa(src_row))
            for key in ("item", "repro", "prep"):
                cand = src_ap.get(key)
                if isinstance(cand, dict) and (cand.get("title") or cand.get("summary") or cand.get("acceptance")):
                    return cand
    if wi:
        try:
            iss = stops.load_issues(c.sr).get(wi)
            if isinstance(iss, dict):
                return iss
        except Exception:  # noqa: BLE001
            pass
        for fetcher in (c.intake_ready, c.intake_repro_pending, c.get_prep_pending):
            if fetcher is None:
                continue
            try:
                for cand in (fetcher() or []):
                    if isinstance(cand, dict) and (cand.get("id") == wi or cand.get("alias") == wi):
                        return cand
            except Exception:  # noqa: BLE001
                pass
    return None


def _diagnose_quota_check(c: _Ctx) -> tuple[str, str | None]:
    """Check whether a healthy pool exists for `research` diagnosis: returns `(ok|wait|fail, reason)`."""
    if not c.sched_cfg:
        return "ok", None
    pools = c.sched_cfg.get("pools")
    task_types = c.sched_cfg.get("task_types")
    if isinstance(pools, dict) and isinstance(task_types, dict):
        candidates = task_types.get("research") or list(pools.keys())
        enabled = [
            p for p in candidates
            if isinstance(pools.get(p), dict) and pools[p].get("enabled", True) is not False
        ]
        if not enabled:
            return "fail", "no_enabled_pool"
        health = env_health.entries(c.sr)
        if all((health.get(f"pool:{p}") or {}).get("kind") == "config" for p in enabled):
            return "fail", "pool_config_error"
    import quota_runs
    try:
        if not quota_runs._balancing_on(c.sched_cfg):
            return "ok", None
        pick = quota_runs.quota_pick(c.sr, c.sched_cfg, "research", now=c.now)
    except Exception as exc:  # noqa: BLE001
        return "fail", f"quota_pick_error:{type(exc).__name__}"
    if pick.get("pool") is not None:
        return "ok", None
    rejected = pick.get("rejected") or []
    if not rejected:
        return "fail", "no_configured_pool"
    reasons = [str(r.get("reason") or "") for r in rejected if isinstance(r, dict)]
    if reasons and all(r.startswith("config:") or r in ("disabled", "no_runner", "unsupported") for r in reasons):
        return "fail", ",".join(reasons)
    return "wait", "no_eligible_pool"


def _new_diagnose(c: _Ctx) -> None:
    """Launch read-only AI diagnostician runs for pending `failure_triage` items, with HITL fallback."""
    diag_cap = int((c.cfg or {}).get("diagnose_max_concurrent", 1))
    diag_timeout = int((c.cfg or {}).get("diagnose_timeout_sec", 600))
    wait_cap = max(1, int((c.cfg or {}).get("diagnose_wait_cap_ticks", 3)))
    active = _active_diagnose_count(c.store)

    for rec in failure_triage.list_failures(c.sr, states=("pending",)):
        try:
            bypass = _failure_bypass_reason(c.sr, rec, c.cfg or {})
            if bypass:
                _open_or_suppress_escalation(
                    c.sr, rec,
                    reason=f"Bypassed auto-replan ({bypass}): {rec.get('error_detail') or rec.get('error_code')}",
                    out=c.out, now=c.now, store=c.store, notify_ctx=c.hitl_ctx, intake_repro=c.intake_repro,
                )
                continue

            if diag_cap <= 0:
                _open_or_suppress_escalation(
                    c.sr, rec, reason="diagnose_max_concurrent=0; escalating directly to HITL.",
                    out=c.out, now=c.now, store=c.store, notify_ctx=c.hitl_ctx, intake_repro=c.intake_repro,
                )
                continue

            q_state, q_reason = _diagnose_quota_check(c)
            if q_state == "fail":
                _open_or_suppress_escalation(
                    c.sr, rec, reason=f"Diagnostician pool unavailable ({q_reason}).",
                    out=c.out, now=c.now, store=c.store, notify_ctx=c.hitl_ctx, intake_repro=c.intake_repro,
                )
                continue

            if q_state == "wait" or active >= diag_cap or c.limit("background") - c.store.count("background") <= 0:
                wt = int(rec.get("wait_ticks") or 0) + 1
                if wt >= wait_cap:
                    why = q_reason if q_state == "wait" else "no_slot"
                    _open_or_suppress_escalation(
                        c.sr, rec, reason=f"Diagnostician wait cap ({wt}/{wait_cap} ticks, {why}) exceeded.",
                        out=c.out, now=c.now, store=c.store, notify_ctx=c.hitl_ctx, intake_repro=c.intake_repro,
                    )
                else:
                    failure_triage.update_failure(c.sr, rec["failure_key"], wait_ticks=wt, now=c.now)
                continue

            cp = stops.read_checkpoint(c.sr, rec["checkpoint_ref"], fail_open=True) if rec.get("checkpoint_ref") else None
            diag_cwd, cleanup_cwd = _diagnose_cwd(c, rec)
            diag_cwd = diag_cwd.resolve()
            import quota_runs
            branch: str | None = None
            is_plain = quota_runs._plain_directory(diag_cwd)
            if not is_plain:
                branch = _git_branch(str(diag_cwd))
                if branch is None:
                    fallback_dir = _private_dir(
                        ap_dir(c.sr) / "diagnose" / failure_triage.safe_failure_key(rec["failure_key"])
                    ).resolve()
                    if quota_runs._plain_directory(fallback_dir):
                        diag_cwd = fallback_dir
                        cleanup_cwd = True
                        is_plain = True
                    else:
                        branch = _git_branch(str(fallback_dir))
                        if branch is not None:
                            diag_cwd = fallback_dir
                            cleanup_cwd = True
            dir_id = _directory_id(diag_cwd)
            wi_data = _load_work_item_context(c, rec)
            prompt_text = failure_triage.build_diagnose_prompt(rec, checkpoint=cp, work_item_data=wi_data)
            prompt_path = _prompt_file(c.sr, f"diag-{rec['failure_key']}", prompt_text)
            run_id = f"diag-{c.now.strftime('%Y%m%d%H%M%S')}-{os.urandom(3).hex()}"
            diag_meta = {
                "failure_key": rec["failure_key"],
                "source": rec["source"],
                "source_run_id": rec.get("run_id"),
                "work_item": rec.get("work_item"),
                "cleanup_cwd": cleanup_cwd,
            }
            sa = {
                "cwd": str(diag_cwd),
                "directory_id": dir_id,
                **({"plain_directory": True} if is_plain else {}),
                "prompt_file": prompt_path,
                "task_type": "research",
                "write_access": False,
                "tools": [],
                "sandbox": False,
                "timeout": diag_timeout,
                "autopilot": {"diagnose": diag_meta},
            }
            c.store.create_run(
                run_id, kind="background", status="queued",
                work_item_ref=rec.get("work_item"),
                worktree=str(diag_cwd),
                branch=branch,
                task_type="research", start_args=sa,
            )
            res = _launch_row(c, c.store.get_run(run_id))
            if res == "started":
                failure_triage.update_failure(
                    c.sr,
                    rec["failure_key"],
                    state="diagnosing",
                    diagnose_run_id=run_id,
                    diagnose_attempts=int(rec.get("diagnose_attempts") or 0) + 1,
                    wait_ticks=0,
                    append_trace=[f"started diagnostician {run_id}"],
                    now=c.now,
                )
                c.out["diagnose_started"].append({
                    "failure_key": rec["failure_key"],
                    "run_id": run_id,
                    "work_item": rec.get("work_item"),
                })
                active += 1
            elif res in ("no_slot", "no_quota"):
                c.store.delete_run(run_id)
                if cleanup_cwd and _inside_diagnose_dir(c.sr, str(diag_cwd)):
                    shutil.rmtree(diag_cwd, ignore_errors=True)
                wt = int(rec.get("wait_ticks") or 0) + 1
                if wt >= wait_cap:
                    _open_or_suppress_escalation(
                        c.sr, rec, reason=f"Diagnostician wait cap ({wt}/{wait_cap} ticks, {res}) exceeded.",
                        out=c.out, now=c.now, store=c.store, notify_ctx=c.hitl_ctx, intake_repro=c.intake_repro,
                    )
                else:
                    failure_triage.update_failure(c.sr, rec["failure_key"], wait_ticks=wt, now=c.now)
            else:
                launched_row = c.store.get_run(run_id)
                err_code = (launched_row or {}).get("error_code") or res
                if launched_row is not None:
                    l_sa = _sa(launched_row)
                    _ap(l_sa)["diagnose_done"] = True
                    _ap(l_sa)["processed"] = launched_row["status"]
                    c.store.transition(run_id, [launched_row["status"]], "done", start_args=l_sa)
                if cleanup_cwd and _inside_diagnose_dir(c.sr, str(diag_cwd)):
                    shutil.rmtree(diag_cwd, ignore_errors=True)
                _open_or_suppress_escalation(
                    c.sr, rec,
                    reason=f"Diagnostician launch failed ({res}, error_code={err_code}).",
                    out=c.out, now=c.now, store=c.store, notify_ctx=c.hitl_ctx, intake_repro=c.intake_repro,
                )
        except Exception as exc:  # noqa: BLE001 - meta-failure guarantee
            _open_or_suppress_escalation(
                c.sr, rec, reason=f"Diagnostician launch exception: {type(exc).__name__}: {exc}",
                out=c.out, now=c.now, store=c.store, notify_ctx=c.hitl_ctx, intake_repro=c.intake_repro,
            )


def _format_plan_adjustment(diag: dict) -> str:
    pa = diag.get("plan_adjustment") if isinstance(diag.get("plan_adjustment"), dict) else {}
    lines = ["AI diagnostician replan guidance:"]
    if diag.get("root_cause"):
        lines.append(f"Root cause: {diag['root_cause']}")
    if pa.get("new_approach"):
        lines.append(f"New approach: {pa['new_approach']}")
    if pa.get("revised_steps"):
        lines.append("Revised steps:")
        lines.extend(f"- {s}" for s in pa["revised_steps"])
    if pa.get("avoid"):
        lines.append("Avoid repeating:")
        lines.extend(f"- {s}" for s in pa["avoid"])
    return "\n".join(lines)


def _emit_cannot_reproduce_notice(
    sr: Path,
    rec: dict,
    diag: dict,
    repro_res: dict,
    *,
    now: dt.datetime,
    ctx: dict | None = None,
) -> dict:
    """Emit standalone traceable HITL notice after Option A `confirm_cannot_reproduce` decline."""
    meta = rec.get("meta") if isinstance(rec.get("meta"), dict) else {}
    wi_ref = meta.get("ref") or rec.get("work_item") or rec["failure_key"]
    src_run = rec.get("run_id") or repro_res.get("run_id") or "-"
    ev_lines = [f"- {e}" for e in (diag.get("evidence") or [])[:5]]
    body = "\n".join([
        f"Bug {wi_ref} was declined (`cannot_reproduce`) after AI diagnostician evidence review.",
        f"Failure key: {rec['failure_key']} | Repro run: {src_run}",
        f"Diagnosis ({diag.get('confidence')}): {diag.get('root_cause') or '-'}",
        *(["Evidence verified:", *ev_lines] if ev_lines else []),
        f"Repro evidence: {repro_res.get('evidence') or '-'}",
        f"Reopen if needed: `delivery.py work-item edit {wi_ref} --review --note \"<new info>\" --by <who>`",
    ])
    notice = hitl.post_notice(
        sr,
        hitl_type="triage_decision",
        title=f"Bug {wi_ref} declined (cannot_reproduce, AI verified)",
        body=body,
        urgency="normal",
        work_item_id=str(rec.get("work_item") or wi_ref),
        run_id=rec.get("run_id"),
        origin={
            "kind": hitl.ORIGIN_NOTICE,
            "record_kind": "failure_triage",
            "ref": rec["failure_key"],
            "work_item": rec.get("work_item"),
            "run_id": rec.get("run_id"),
            "purpose": "cannot_reproduce_notice",
        },
        payload={
            "kind": "notice",
            "source": "failure_triage:cannot_reproduce",
            "work_item_ref": wi_ref,
            "failure_key": rec["failure_key"],
            "run_id": str(src_run),
            "confidence": str(diag.get("confidence") or ""),
            "root_cause": str(diag.get("root_cause") or ""),
            "evidence": [str(e) for e in (diag.get("evidence") or [])[:5]],
        },
        now=now,
    )
    try:
        hitl.notify(sr, notice["id"], **(ctx or {}))
    except Exception:  # noqa: BLE001
        pass
    return notice


def _source_pool_invalid(src_row: dict, rec: dict, sched_cfg: dict | None) -> bool:
    """True when an unpinned triage target's bound pool/model is disabled, mismatched, or rejected with model_not_found."""
    sa = _sa(src_row)
    if sa.get("pinned_pool"):
        return False
    err_code = str(src_row.get("error_code") or rec.get("error_code") or "")
    if err_code in ("model_not_found", "pool_disabled"):
        return True
    if not isinstance(sched_cfg, dict):
        return False
    import scheduling
    pool = src_row.get("pool") or sa.get("pool")
    if not pool:
        return False
    pools = sched_cfg.get("pools") or {}
    pcfg = pools.get(pool)
    if not isinstance(pcfg, dict) or not pcfg.get("enabled", True):
        return True
    host = src_row.get("host") or sa.get("host")
    if host and pcfg.get("host") != host:
        return True
    tt = scheduling.task_type_for(sa.get("kind"), src_row.get("task_type") or sa.get("task_type"), sched_cfg)
    tt_pools = (sched_cfg.get("task_types") or {}).get(tt)
    if isinstance(tt_pools, list) and tt_pools and pool not in tt_pools:
        return True
    return False


def _diagnose_finished(
    sr: Path,
    store: RunStore,
    items: _Items,
    cfg: dict,
    out: dict,
    now: dt.datetime,
    intake_repro: Callable[[str, dict], Any] | None = None,
    intake_split: Callable[[str, list[dict]], list[dict]] | None = None,
    sched_cfg: dict | None = None,
) -> None:
    """Process completed/failed/interrupted/config-blocked `diagnose` runs with full safety rails."""
    rows_to_check: list[tuple[str, dict]] = []
    for st in ("ready", "manual", "failed", "interrupted", "waiting"):
        for row in _rows(store, st):
            ap = _ap(_sa(row))
            if not ap.get("diagnose") or ap.get("diagnose_done"):
                continue
            if st == "waiting" and row.get("error_code") not in run_outcome.CONFIG_ERRORS:
                continue
            rows_to_check.append((st, row))

    for status, row in rows_to_check:
        sa = _sa(row)
        ap = _ap(sa)
        diag_meta = ap["diagnose"]
        fkey = diag_meta.get("failure_key") or ""
        rec = failure_triage.load_failure(sr, fkey, fail_open=True)
        if rec is None:
            rec = {
                "schema": 1,
                "failure_key": fkey or f"ft-missing-{row['run_id']}",
                "source": diag_meta.get("source") or "run_failed",
                "work_item": diag_meta.get("work_item"),
                "run_id": diag_meta.get("source_run_id"),
                "checkpoint_ref": diag_meta.get("work_item"),
                "state": "diagnosing",
                "error_code": row.get("error_code"),
                "error_detail": row.get("error_detail"),
                "failure_trace": [f"diagnostician {row['run_id']} finished with missing triage record"],
                "replan_count": 0,
                "max_replans": int(cfg.get("max_replans", 2)),
                "meta": {},
            }
        try:
            if diag_meta.get("cleanup_cwd") and _inside_diagnose_dir(sr, row.get("worktree")):
                shutil.rmtree(row["worktree"], ignore_errors=True)
            ap["diagnose_done"] = True
            ap["processed"] = status
            store.transition(row["run_id"], [status], "done", start_args=sa)

            if status != "ready":
                err_code = row.get("error_code") or status
                err_msg = ((sa.get("last_result") or {}).get("error") or {}).get("message") or row.get("error_detail") or err_code
                _open_or_suppress_escalation(
                    sr,
                    rec,
                    reason=f"Diagnostician run {row['run_id']} ended {status} ({err_code}: {err_msg})",
                    out=out,
                    now=now,
                    store=store,
                    notify_ctx=items.ctx,
                    intake_repro=intake_repro,
                )
                out["diagnose_finished"].append({"failure_key": rec["failure_key"], "run_id": row["run_id"], "action": "hitl", "meta_failure": err_code})
                continue

            text = ((sa.get("last_result") or {}).get("text")) or ""
            parsed = failure_triage.parse_diagnose_payload(text)

            wi = rec.get("work_item") or rec.get("checkpoint_ref")
            paused = open_hitl = hard_gate = False
            if wi:
                try:
                    iss = stops.load_issues(sr).get(wi)
                    paused = bool(isinstance(iss, dict) and iss.get("paused"))
                    open_hitl = bool(stops.open_items_for(sr, iss or wi))
                except Exception:  # noqa: BLE001
                    pass
            rail_res = failure_triage.apply_diagnosis_rails(
                rec, parsed, paused=paused, open_hitl=open_hitl, hard_gate=hard_gate,
            )
            action = rail_res["action"]
            diagnosis = rail_res["diagnosis"]

            if action == "replan":
                new_rc = int(rec.get("replan_count") or 0) + 1
                applied_replan = False
                guidance = _format_plan_adjustment(diagnosis)
                if rec.get("source") in ("run_failed", "run_manual", "launch_failed") and rec.get("run_id"):
                    src_row = store.get_run(rec["run_id"])
                    if src_row is not None and src_row["status"] in ("failed", "manual", "interrupted"):
                        src_sa = _sa(src_row)
                        src_ap = _ap(src_sa)
                        custody = src_ap.get("custody")
                        if (_head_code(src_row) is None
                                and _effective_liveness(src_row) == "exited"
                                and custody not in ("abandoned", "releasing", "released", "stopped")):
                            eff_sched = sched_cfg
                            if eff_sched is None:
                                try:
                                    import quota_runs
                                    eff_sched = quota_runs.load_config()
                                except Exception:  # noqa: BLE001
                                    eff_sched = None
                            reset_pool = _source_pool_invalid(src_row, rec, eff_sched)
                            use_resume = False if reset_pool else bool(_session(src_row))
                            if use_resume:
                                prompt_path = _prompt_file(
                                    sr, f"{src_row['run_id']}-replan{new_rc}", _resume_text(src_ap, guidance)
                                )
                            else:
                                prompt_path = _build_restart_prompt(
                                    sr, src_row, src_sa, src_ap,
                                    suffix=f"replan{new_rc}",
                                    extra_parts=[guidance],
                                )
                            if prompt_path:
                                trans_extra: dict[str, Any] = {}
                                if reset_pool:
                                    _, clear_fields = _unbind_pool(src_row, src_sa)
                                    trans_extra = {
                                        **clear_fields,
                                        "error_code": None,
                                        "error_detail": None,
                                    }
                                src_ap["resume"] = {
                                    "prompt_file": prompt_path,
                                    "reason": "diagnose_replan" if use_resume else "restart",
                                    **({} if use_resume else {"auto_continue": True}),
                                }
                                src_ap.pop("processed", None)
                                src_ap.pop("hold_messages", None)
                                if store.transition(
                                    src_row["run_id"],
                                    [src_row["status"]],
                                    "queued",
                                    start_args=src_sa,
                                    exclude_custody=("abandoned", "releasing", "released", "stopped"),
                                    **trans_extra,
                                ):
                                    applied_replan = True
                elif rec.get("source") == "stop_stall" and rec.get("checkpoint_ref"):
                    pa = diagnosis.get("plan_adjustment") if isinstance(diagnosis.get("plan_adjustment"), dict) else {}
                    stops.write_checkpoint(
                        sr,
                        rec["checkpoint_ref"],
                        state="replanning",
                        incomplete=True,
                        needs_replan=False,
                        replan_count=new_rc,
                        diagnosis=diagnosis,
                        next_command_or_prompt=pa.get("new_approach") or diagnosis.get("root_cause") or "",
                    )
                    stops.remove_stall(sr, rec["checkpoint_ref"])
                    applied_replan = True
                elif rec.get("source") == "prep_failed" and rec.get("work_item"):
                    attempts = _load_prep_attempts(sr)
                    if isinstance(attempts, dict) and rec["work_item"] in attempts:
                        attempts.pop(rec["work_item"], None)
                        _write_private(_prep_attempts_path(sr), json.dumps(attempts))
                    _set_prep_settled(store, rec, "replan")
                    applied_replan = True
                elif rec.get("source") in ("repro_failed", "repro_not_reproduced") and rec.get("work_item"):
                    attempts = _load_attempts(sr)
                    if isinstance(attempts, dict) and rec["work_item"] in attempts:
                        attempts.pop(rec["work_item"], None)
                        _write_private(_attempts_path(sr), json.dumps(attempts))
                    _store_repro_guidance(sr, rec["work_item"], guidance)
                    _set_repro_option_a_settled(store, rec, "replan")
                    applied_replan = True

                if applied_replan:
                    if failure_triage.load_failure(sr, rec["failure_key"], fail_open=True) is not None:
                        failure_triage.update_failure(
                            sr, rec["failure_key"],
                            state="replanning",
                            replan_count=new_rc,
                            diagnosis=diagnosis,
                            append_trace=[f"replanned (#{new_rc}): {diagnosis.get('root_cause', '')}"],
                            now=now,
                        )
                    out["diagnose_finished"].append({"failure_key": rec["failure_key"], "run_id": row["run_id"], "action": "replan"})
                else:
                    _open_or_suppress_escalation(
                        sr, rec,
                        reason=f"Replan could not be applied automatically: {diagnosis.get('root_cause') or 'no target'}",
                        out=out, now=now, store=store, diagnosis=diagnosis, notify_ctx=items.ctx,
                        intake_repro=intake_repro,
                    )
                    out["diagnose_finished"].append({"failure_key": rec["failure_key"], "run_id": row["run_id"], "action": "hitl"})
                continue

            if action == "split":
                if intake_split is not None and rec.get("work_item"):
                    _set_prep_settled(store, rec, "split")
                    created = intake_split(rec["work_item"], diagnosis.get("subtasks") or [])
                    if failure_triage.load_failure(sr, rec["failure_key"], fail_open=True) is not None:
                        meta = dict(rec.get("meta") or {})
                        meta["split_children"] = created
                        failure_triage.update_failure(
                            sr, rec["failure_key"],
                            state="split",
                            diagnosis=diagnosis,
                            meta=meta,
                            append_trace=[f"split into {len(created)} child item(s)"],
                            now=now,
                        )
                    if rec.get("checkpoint_ref"):
                        stops.write_checkpoint(
                            sr, rec["checkpoint_ref"],
                            state="resolved",
                            incomplete=False,
                            needs_replan=False,
                            diagnosis=diagnosis,
                            handles=[{"stage": "split", "children": [c.get("alias") or c.get("id") for c in created]}],
                        )
                        stops.remove_stall(sr, rec["checkpoint_ref"])
                    out["diagnose_finished"].append({"failure_key": rec["failure_key"], "run_id": row["run_id"], "action": "split", "children": len(created)})
                else:
                    _open_or_suppress_escalation(
                        sr, rec,
                        reason=f"Split requested but split hook unavailable: {diagnosis.get('root_cause') or ''}",
                        out=out, now=now, store=store, diagnosis=diagnosis, notify_ctx=items.ctx,
                        intake_repro=intake_repro,
                    )
                    out["diagnose_finished"].append({"failure_key": rec["failure_key"], "run_id": row["run_id"], "action": "hitl"})
                continue

            if action == "confirm_cannot_reproduce":
                repro_res = (rec.get("meta") or {}).get("repro_result")
                wi_id = rec.get("work_item")
                if intake_repro is not None and wi_id and isinstance(repro_res, dict):
                    res = intake_repro(wi_id, repro_res) or {}
                    src_run = rec.get("run_id") or row["run_id"]
                    _set_repro_option_a_settled(store, rec, "confirmed")
                    _repro_out(out, src_run, wi_id, repro_res, res)
                    if res.get("status") == "declined":
                        notice = _emit_cannot_reproduce_notice(sr, rec, diagnosis, repro_res, now=now, ctx=items.ctx)
                        notice_id = notice["id"]
                    elif _nobody_asked(repro_res, res):
                        wi_ref = (rec.get("meta") or {}).get("ref") or wi_id
                        notice_id = _repro_notice(items, src_run, wi_ref, _repro_reason(repro_res))
                    else:
                        notice_id = None
                    if failure_triage.load_failure(sr, rec["failure_key"], fail_open=True) is not None:
                        failure_triage.update_failure(
                            sr, rec["failure_key"],
                            state="resolved",
                            diagnosis=diagnosis,
                            hitl_id=notice_id,
                            append_trace=[f"confirm_cannot_reproduce: status={res.get('status')} notice={notice_id}"],
                            now=now,
                        )
                    out["diagnose_finished"].append({
                        "failure_key": rec["failure_key"],
                        "run_id": row["run_id"],
                        "action": "confirm_cannot_reproduce",
                        **({"notice_id": notice_id} if notice_id else {}),
                    })
                else:
                    _open_or_suppress_escalation(
                        sr, rec, reason="confirm_cannot_reproduce missing intake_repro hook or repro_result",
                        out=out, now=now, store=store, diagnosis=diagnosis, notify_ctx=items.ctx,
                        intake_repro=intake_repro,
                    )
                    out["diagnose_finished"].append({"failure_key": rec["failure_key"], "run_id": row["run_id"], "action": "hitl"})
                continue

            # action == "hitl" (explicit or rail-downgraded)
            reason = (
                f"Diagnosis safety rail ({rail_res['rail_reason']}): {diagnosis.get('root_cause') or 'escalated'}"
                if rail_res.get("downgraded")
                else (diagnosis.get("root_cause") or "Diagnostician requested HITL")
            )
            _open_or_suppress_escalation(
                sr, rec,
                reason=reason,
                out=out,
                now=now,
                store=store,
                question=diagnosis.get("hitl_question"),
                options=diagnosis.get("hitl_options"),
                recommended=diagnosis.get("hitl_recommended"),
                diagnosis=diagnosis,
                notify_ctx=items.ctx,
                intake_repro=intake_repro,
            )
            out["diagnose_finished"].append({
                "failure_key": rec["failure_key"],
                "run_id": row["run_id"],
                "action": "hitl",
                "downgraded": bool(rail_res.get("downgraded")),
            })
        except Exception as exc:  # noqa: BLE001 - meta-failure guarantee
            _open_or_suppress_escalation(
                sr, rec, reason=f"Diagnostician finish exception: {type(exc).__name__}: {exc}",
                out=out, now=now, store=store, notify_ctx=items.ctx, intake_repro=intake_repro,
            )


def _phase_errors_path(sr: Path) -> Path:
    return ap_dir(sr) / "phase-errors.json"


def _handle_phase_errors(sr: Path, out: dict, now: dt.datetime, *, notify_ctx: dict | None = None) -> None:
    """Track consecutive phase-error streaks and only escalate transient phases after repeated ticks."""
    path = _phase_errors_path(sr)
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        streaks = {str(k): int(v) for k, v in raw.items() if isinstance(v, (int, float))} if isinstance(raw, dict) else {}
    except (OSError, ValueError, TypeError):
        streaks = {}

    cur_errors: dict[str, str] = {}
    for err in out.get("errors") or []:
        phase = str(err.get("phase") or "unknown")
        if phase == "run_store":
            continue  # already escalated directly
        cur_errors[phase] = str(err.get("error") or phase)

    for stale_phase in [p for p in streaks if p not in cur_errors]:
        streaks.pop(stale_phase, None)

    for phase, detail in cur_errors.items():
        wt = streaks.get(phase, 0) + 1
        streaks[phase] = wt
        if wt >= 2 or phase in ("sweep_failures", "diagnose_finished", "new_diagnose"):
            try:
                rec = failure_triage.upsert_failure(
                    sr,
                    source="tick_error",
                    primary_id=phase,
                    episode=_iso(now)[:10],
                    code=detail.split(":", 1)[0][:80],
                    error_code=phase,
                    error_detail=detail,
                    failure_trace=[f"tick phase {phase} (streak={wt}): {detail}"],
                    now=now,
                )
                item = failure_triage.open_escalation_hitl(
                    sr, rec, reason=f"Autopilot phase {phase} failed repeatedly ({wt} ticks): {detail}",
                    notify_ctx=notify_ctx, now=now,
                )
                if item["id"] not in out["failure_hitl_opened"]:
                    out["failure_hitl_opened"].append(item["id"])
            except Exception:  # noqa: BLE001
                pass

    try:
        if streaks:
            _write_private(path, json.dumps(streaks, ensure_ascii=False))
        elif path.exists():
            path.unlink()
    except OSError:
        pass


# -- the tick ---------------------------------------------------------------------------------


def tick(state_root: Path | str, *, now: dt.datetime | None = None, reader: Any = None,
         hitl_ctx: dict | None = None, launcher: Callable[[list[str], str], int] | None = None,
         intake_ready: Callable[[], list[dict]] | None = None,
         intake_start: Callable[[str, str], Any] | None = None,
         resolve_repo: Callable[[str], Path | None] | None = None,
         sched_cfg: dict | None = None,
         intake_repro_pending: Callable[[], list[dict]] | None = None,
         intake_repro: Callable[[str, dict], Any] | None = None,
         intake_only: str | None = None,
         intake_label: Callable[[str], str | None] | None = None,
         self_apply: Callable[[str, str], dict | None] | None = None,
         accept: Callable[[str, str, str, str], dict | None] | None = None,
         on_completed: Callable[[str, str, dict], Any] | None = None,
         ready_reconcile_db: Any = None,
         intake_collect: Callable[[], dict | None] | None = None,
         project_root: Path | str | Callable[[], Path | str | None] | None = None,
         intake_prep_pending: Callable[[], list[dict]] | None = None,
         intake_prep_record: Callable[[str, dict], Any] | None = None,
         repo_branches: Callable[[str, dict | None], list[str]] | None = None,
         intake_auto_dedup: Callable[..., Any] | None = None,
         intake_archive_stale: Callable[..., dict | None] | None = None,
         intake_split: Callable[[str, list[dict]], list[dict]] | None = None,
         available_repos: Callable[[], list[dict]] | None = None,
         intake_telemetry_triage: Callable[..., dict | None] | None = None,
         batched_full_suite_runner: Callable[..., dict | None] | None = None,
         intake_close_nothing_to_do: Callable[..., Any] | None = None,
         intake_create_cleanups: Callable[..., Any] | None = None,
         intake_mark_stale_decision: Callable[..., Any] | None = None,
         intake_reconcile_merged: Callable[..., dict | None] | None = None,
         repo_bootstrap: Callable[[str], dict | None] | None = None) -> dict:
    """Run one tick under an exclusive flock; a busy lock returns `{"busy": True}` (exit 0).

    `intake_only` (an item id or alias) starts new work for that item only, instead of picking the
    next ready one; it still goes through admission, slots and the usual item checks."""
    sr = Path(state_root)
    _private_dir(ap_dir(sr))
    fd = os.open(str(ap_dir(sr) / "tick.lock"), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"busy": True, "message": "another tick running"}
        return _tick(sr, now or _utcnow(), reader, hitl_ctx or {}, launcher, intake_ready, intake_start,
                     resolve_repo, sched_cfg, intake_repro_pending, intake_repro, intake_only, intake_label,
                     self_apply, accept, on_completed, ready_reconcile_db, intake_collect, project_root,
                     intake_prep_pending, intake_prep_record, repo_branches, intake_auto_dedup,
                     intake_archive_stale, intake_split, available_repos,
                     intake_telemetry_triage, batched_full_suite_runner,
                     intake_close_nothing_to_do, intake_create_cleanups,
                     intake_mark_stale_decision, intake_reconcile_merged,
                     repo_bootstrap)
    finally:
        os.close(fd)  # closing releases the flock


def _sysmon_phase(
    sr: Path,
    store: RunStore,
    admission_info: dict | None,
    now: dt.datetime,
    out: dict,
    reader: Any = None,
    sysmon_plugin: Any = None,
    cfg: dict | None = None,
) -> None:
    """Periodically sample host resources via the installed sysmon plugin and emit sustained anomalies."""
    import telemetry as telemetry_mod
    # Unit tests inject a fake `reader` to avoid real host OS probes; skip implicit host sysmon then.
    if sysmon_plugin is None and reader is not None and not os.environ.get(telemetry_mod.SYSMON_ENV):
        return
    enabled, interval_s = _periodic_cfg(cfg or {}, "sysmon", 30)
    if not enabled or not _periodic_due(sr, "sysmon", interval_s, now):
        return
    mod = sysmon_plugin if sysmon_plugin is not None else telemetry_mod.discover_sysmon()
    if mod is None or not callable(getattr(mod, "collect_sample", None)):
        return
    active_runs = [
        {
            "run_id": r.get("run_id"),
            "work_item_ref": r.get("work_item_ref"),
            "kind": r.get("kind"),
            "host": r.get("host"),
            "pid": r.get("pid"),
        }
        for r in _rows(store, "running")
    ]

    def _record_signal(payload: dict) -> None:
        import signals as signals_mod
        signals_mod.append_event(
            sr,
            {
                "kind": "sysmon_anomaly",
                "at": payload.get("ts") or signals_mod.iso_now(),
                "host": "sysmon",
                "session": "autopilot-tick",
                "fingerprint": payload.get("fingerprint") or "",
                "detail": str(payload.get("summary") or "")[:signals_mod.MAX_DETAIL],
                "features": {
                    "code": str(payload.get("code") or ""),
                    "mech": str(payload.get("top_actor") or ""),
                },
            },
            now_dt=now,
        )

    snap = mod.collect_sample(
        sr,
        active_runs=active_runs,
        admission=admission_info,
        now_s=now.timestamp(),
        reader=reader,
        emit_signals=True,
        record_fn=_record_signal,
    )
    out["sysmon"] = {
        "collected_at": snap.get("collected_at"),
        "anomalies": len(snap.get("anomalies") or []),
        "signals_emitted": int(snap.get("signals_emitted") or 0),
    }
    _record_periodic(sr, "sysmon", now, out["sysmon"])


def _phase(out: dict, sr: Path, name: str, fn: Callable[..., Any], *args: Any) -> Any:
    """One tick phase: a failure is recorded and the tick goes on to the next phase."""
    t0 = time.monotonic()
    try:
        return fn(*args)
    except Exception as exc:  # noqa: BLE001
        out["errors"].append({"phase": name, "error": f"{type(exc).__name__}: {exc}"})
        _log(sr, "phase_failed", phase=name, error=f"{type(exc).__name__}: {exc}")
        return None
    finally:
        elapsed_ms = int(round((time.monotonic() - t0) * 1000))
        out.setdefault("phase_timings_ms", {})[name] = elapsed_ms


def _measurable_rows(rows: list[dict]) -> list[dict]:
    """The running rows whose process can be measured as that run's own: a pid shared with another
    running row (the long-lived bot serves every chat row) or one whose recorded start time is missing
    or no longer matches the live process (pid reuse) would give a wrong peak, so the row is left out
    of the pid sampling. Rows without a pid stay in: they only keep their peak settled."""
    shared = {pid for pid, n in Counter(r["pid"] for r in rows if r.get("pid")).items() if n > 1}
    out = []
    for r in rows:
        pid = r.get("pid")
        if pid and (pid in shared or not r.get("pid_started_at")
                    or liveness.check_process(pid, r["pid_started_at"]) != "live"):
            pid = None
        out.append({"run_id": r["run_id"], "kind": r["kind"], "pid": pid})
    return out


def _background_quota_cap(sr: Path, cfg: dict, sched_cfg: dict | None, now: dt.datetime) -> int | None:
    """The quota cap for auto background slots (None when background is fixed or quota unknown)."""
    if slot_sizing.spec("background", cfg)["mode"] != "auto":
        return None
    import quota_runs
    return quota_runs.quota_cap(sr, sched_cfg, now)


def _record_slot_sizing(sr: Path, store: RunStore, cfg: dict, decision: Any, now: dt.datetime,
                        reader: Any, intake_ready: Callable[[], list[dict]] | None = None,
                        resolve_repo: Callable[[str], Path | None] | None = None,
                        quota_cap: int | None = None,
                        readings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Once per tick: feed the admission result into the auto slot levels and measure running runs.

    Returns a per-kind snapshot (including fixed limits and demand counts) for scheduling history.
    When every slot kind is a fixed integer, no slot-sizing files are written and no RSS sampling runs."""
    any_auto = slot_sizing.any_auto(cfg)
    if readings is None:
        adm_enabled = bool((cfg.get("admission") or {}).get("enabled", True))
        readings = (
            (decision.readings if decision is not None else {})
            if (adm_enabled or not any_auto)
            else admission.read_readings(sr, reader=reader)
        )
    admitted = bool(decision is not None and decision.admit)
    boot = liveness.boot_time(reader)
    running = [{"run_id": r["run_id"], "kind": _slot_kind(r), "pid": r.get("pid"), "pid_started_at": r.get("pid_started_at")}
               for r in store.list_runs(status="running", limit=BIG)
               if not boot or not r.get("boot_time") or r["boot_time"] == boot]
    queued = Counter(_slot_kind(r) for r in store.list_runs(status="queued", limit=BIG))
    startable = 0
    ready_items: list[dict] | None = None
    if (
        admitted
        and intake_ready is not None
        and any_auto
        and slot_sizing.spec("background", cfg)["mode"] == "auto"
        and slot_sizing.is_enabled("background", cfg)
    ):
        try:  # items the tick could start (the same checks as `_pick`) are demand for background slots
            ready_items = list(intake_ready())
            skip = _busy(store) | _blocked_items(sr)
            startable = sum(1 for i in ready_items if i["id"] not in skip and not _unstartable(resolve_repo, i))
        except Exception:  # noqa: BLE001 - unknown demand counts as none
            ready_items = None
            startable = 0
    slot_details: dict[str, dict[str, Any]] = {}
    adm_cfg = cfg.get("admission") or autopilot_config.DEFAULTS["admission"]
    early_signs = admission.early_pressure(adm_cfg, readings or {}, sr, now)
    for kind in autopilot_config.DEFAULTS["slots"]:
        running_k = sum(1 for r in running if r["kind"] == kind)
        observed_waiting = queued[kind] + (startable if kind == "background" else 0)
        # A full chat slot denies instead of queueing: assume one more request would come for AIMD only.
        aimd_waiting = 1 if kind == "chat" else observed_waiting
        try:
            detail = slot_sizing.limit_detail(
                kind, state_root=sr, config=cfg, readings=readings, record=any_auto, now=now,
                admitted=admitted, running=running_k, waiting=aimd_waiting, quota_cap=quota_cap,
                early_pressure_signs=early_signs,
            )
            detail["waiting"] = observed_waiting
            slot_details[kind] = detail
            if detail.get("early_pressure"):
                early_signs = detail["early_pressure"]
        except autopilot_config.AutopilotConfigError:
            continue  # an unreadable value of one kind does not stop the others
    if any_auto:
        slot_sizing.sample_runs(sr, _measurable_rows(running), reader=reader, now=now)
    return {"slot_sizing": slot_details, "early_pressure": early_signs, "ready_items": ready_items}


def _intake_collect(
    sr: Path,
    cfg: dict,
    now: dt.datetime,
    out: dict,
    intake_collect: Callable[[], dict | None] | None,
) -> None:
    """Periodically run registered intake collectors subject to per-project cooldown."""
    if intake_collect is None:
        return
    if cfg.get("intake_collect_enabled") is False:
        return
    raw_interval = cfg.get("intake_collect_interval_seconds")
    interval = 600.0 if raw_interval is None else float(raw_interval)
    state = _read_intake_collect_state(sr)
    projects = state.setdefault("projects", {})
    project_key = getattr(intake_collect, "project_key", None) or "default"
    proj_state = projects.get(project_key) if isinstance(projects.get(project_key), dict) else {}
    last_run_at = proj_state.get("last_run_at")
    if interval > 0 and last_run_at:
        age = _age_s(last_run_at, now)
        if age is not None and 0 <= age < interval:
            return

    now_iso = _iso(now)
    try:
        res = intake_collect()
    except Exception as exc:  # noqa: BLE001 - collection failure never breaks the tick
        out["warnings"].append(f"intake collect failed: {type(exc).__name__}: {exc}")
        _log(sr, "intake_collect_failed", error=f"{type(exc).__name__}: {exc}")
        return

    if not isinstance(res, dict):
        res = {}
    raw_warnings = [w.strip() for w in (res.get("warnings") or []) if isinstance(w, str) and w.strip()]
    for w in raw_warnings:
        if w not in out["warnings"]:
            out["warnings"].append(w)
    if isinstance(res.get("warning"), str) and res["warning"].strip() and res["warning"].strip() not in out["warnings"]:
        out["warnings"].append(res["warning"].strip())
    if res.get("skipped") and not res.get("warning") and not raw_warnings:
        out["warnings"].append(f"intake collect skipped: {res['skipped']}")

    raw_sources = proj_state.get("sources")
    sources_map = dict(raw_sources) if isinstance(raw_sources, dict) else {}
    for src_entry in res.get("sources") or []:
        if not isinstance(src_entry, dict) or not src_entry.get("source"):
            continue
        src_name = str(src_entry["source"])
        src_rec: dict[str, Any] = {
            "last_run_at": now_iso,
            "collected": int(src_entry.get("collected") or 0),
            "added": int(src_entry.get("added") or 0),
            "deduped": int(src_entry.get("deduped") or 0),
            **({"reconciled": int(src_entry.get("reconciled") or 0)} if src_entry.get("reconciled") else {}),
        }
        already_warned = any(w.startswith(f"{src_name}:") for w in raw_warnings)
        if src_entry.get("skipped"):
            src_rec["skipped"] = src_entry["skipped"]
            if not src_entry.get("warning") and not already_warned:
                w_msg = f"intake collect ({src_name}) skipped: {src_entry['skipped']}"
                if w_msg not in out["warnings"]:
                    out["warnings"].append(w_msg)
        if isinstance(src_entry.get("warning"), str) and src_entry["warning"].strip():
            src_rec["warning"] = src_entry["warning"].strip()
            if not already_warned:
                w_msg = f"{src_name}: {src_rec['warning']}"
                if w_msg not in out["warnings"] and src_rec["warning"] not in out["warnings"]:
                    out["warnings"].append(w_msg)
        sources_map[src_name] = src_rec

    projects[project_key] = {
        "last_run_at": now_iso,
        "collected": int(res.get("collected") or 0),
        "added": int(res.get("added") or 0),
        "deduped": int(res.get("deduped") or 0),
        **({"reconciled": int(res.get("reconciled") or 0)} if res.get("reconciled") else {}),
        "sources": sources_map,
    }
    _write_intake_collect_state(sr, state)
    out["intake_collect"] = {
        "project": project_key,
        "collected": int(res.get("collected") or 0),
        "added": int(res.get("added") or 0),
        "deduped": int(res.get("deduped") or 0),
        **({"reconciled": int(res.get("reconciled") or 0)} if res.get("reconciled") else {}),
        **({"skipped": res["skipped"]} if res.get("skipped") else {}),
    }


def _should_defer_wake(sr: Path, row: dict | None, store: RunStore | None = None) -> bool:
    """True when a keyed wake entry for `row` was not handled yet and must remain pending."""
    if row is None:
        return False
    sa = _sa(row)
    ap = _ap(sa)
    custody = ap.get("custody")
    if custody in ("abandoned", "releasing", "released"):
        return False
    if row["status"] == "done":
        return custody != "stopped" and _has_pending_h4_rework(sr, row)
    if row["status"] in ("queued", "failed"):
        return False
    if row["status"] == "running":
        return True
    if row["status"] == "waiting" and row.get("wait_reason") in TIMED_WAITS:
        return True
    if _effective_liveness(row) != "exited":
        return True
    if _queued_messages(sr, row["run_id"]):
        return True
    if row["status"] == "waiting" and row.get("wait_reason") == "human":
        seen = set(ap.get("answered", []))
        if any((a.get("origin") or {}).get("purpose") != NOTICE and a["id"] not in seen
               for a in hitl.answers_for_run(sr, row["run_id"])):
            return True
    if row["status"] == "waiting" and row.get("wait_reason") == EXTERNAL_WAIT_REASON:
        if store is None:
            return False
        seen = set(ap.get("answered_external_waits") or [])
        waits = (
            store.list_external_waits(owner_kind="run", owner_id=row["run_id"], limit=200)
            + store.list_external_waits(run_id=row["run_id"], limit=200)
        )
        if any(w["status"] in ("resolved", "cancelled", "expired") and w["wait_id"] not in seen for w in waits):
            return True
    if row["status"] == "manual" and (
        _pending_h6_answer(sr, row) is not None
        or _latest_h6_unconsumed(sr, row, RESOLVE_AND_MERGE) is not None
    ):
        return True
    if row["status"] == "ready" and custody != "stopped" and _has_pending_h4_rework(sr, row):
        return True
    return False


def _consume_handled_wakes(sr: Path, store: RunStore, keyed_runs: list[dict[str, Any]]) -> None:
    """Consume only keyed wakes whose run was handled, using compare-and-delete against the snapshot."""
    for entry in keyed_runs:
        rid = entry.get("run_id") if isinstance(entry, dict) else None
        if not rid:
            continue
        row = store.get_run(rid)
        if _should_defer_wake(sr, row, store):
            wake.mark_deferred(sr, rid)
            continue
        wake.consume_run(
            sr,
            rid,
            expected_updated_at=entry.get("updated_at"),
            expected_tokens=entry.get("tokens"),
            expected_seq=entry.get("seq"),
        )


def _admission_payload(
    adm_enabled: bool,
    decision: admission.Decision,
    *,
    budget: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "enabled": adm_enabled,
        "admit": decision.admit,
        "level": decision.level,
        "reasons": decision.reasons,
    }
    if decision.throttle_reasons:
        payload["throttle_reasons"] = decision.throttle_reasons
    if decision.throttle_severity is not None:
        payload["throttle_severity"] = decision.throttle_severity
    if decision.max_background_slots is not None:
        payload["max_background_slots"] = decision.max_background_slots
    top = decision.readings.get("top_processes") if isinstance(decision.readings, dict) else None
    if top:
        payload["top_processes"] = top
    payload["state"] = _admission_state(payload, budget)
    return payload


def _check_starvation(
    sr: Path, store: RunStore, items: _Items | None, cfg: dict[str, Any],
    decision: admission.Decision | None, intake_ready: Any, intake_only: str | None,
    reader: Any, now: dt.datetime, out: dict[str, Any],
    cached_ready: list[dict[str, Any]] | None = None,
) -> None:
    if decision is None or intake_only:
        return
    try:
        if not slot_sizing.is_enabled("background", cfg):
            starvation.reset(sr)
            return
    except Exception:  # noqa: BLE001 - malformed slot config handled by slot_sizing phase
        pass
    running = store.count("background")
    ready_items: list[dict[str, Any]] = []
    if cached_ready is not None:
        ready_items = [i for i in cached_ready if isinstance(i, dict)]
        ready_auto_start = sum(1 for i in ready_items if i.get("auto_start", True) is not False)
    elif running > 0:
        ready_auto_start = 0
    elif not decision.admit:
        # Preserve starvation cooldown while admission is closed without re-reading intake.
        ready_auto_start = 1
    else:
        if intake_ready is not None:
            try:
                raw_ready = intake_ready()
                if isinstance(raw_ready, list):
                    ready_items = [i for i in raw_ready if isinstance(i, dict)]
            except Exception as exc:  # noqa: BLE001 - starvation check never breaks the tick
                _log(sr, "starvation_ready_failed", error=f"{type(exc).__name__}: {exc}")
                return
        ready_auto_start = sum(1 for i in ready_items if i.get("auto_start", True) is not False)
    active_maint = out.get("active_maintenance") or _read_active_maintenance(sr, now=now, reader=reader)
    budget_info = out.get("budget") if isinstance(out.get("budget"), dict) else {}
    maintenance_active = bool(active_maint) or bool(budget_info.get("busy"))
    blocked_by_manual = sum(
        1 for s in out.get("skipped") or []
        if isinstance(s, dict) and s.get("reason") == "blocked_by_manual_run"
    )
    skipped_reasons: dict[str, int] = {}
    for s in out.get("skipped") or []:
        if isinstance(s, dict) and s.get("reason"):
            reason = str(s["reason"])
            skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1
    is_synthetic_closed = cached_ready is None and running == 0 and not decision.admit
    effective_blocked = 0 if is_synthetic_closed else blocked_by_manual
    effective_startable = max(0, ready_auto_start - effective_blocked)
    adm_cfg = cfg.get("admission") or {}
    evt = starvation.check(
        sr,
        ready_auto_start=ready_auto_start,
        admit=bool(decision.admit),
        running=running,
        active_maintenance=1 if maintenance_active else 0,
        blocked_by_manual=effective_blocked,
        unstartable=0,
        skipped_reasons=skipped_reasons,
        threshold_min=adm_cfg.get("starvation_threshold_min", starvation.DEFAULT_THRESHOLD_MIN),
        cooldown_min=adm_cfg.get("starvation_cooldown_min", starvation.DEFAULT_COOLDOWN_MIN),
        now=now,
        record=True,
    )
    if evt is None:
        has_real_ready = not is_synthetic_closed and (cached_ready is not None or running == 0)
        if running > 0 or maintenance_active or (has_real_ready and effective_startable <= 0):
            close_reason = "running_active" if running > 0 else ("maintenance_active" if maintenance_active else "no_startable_items")
            for notice in hitl.list_items(sr, status="open", include_notices=True):
                origin = notice.get("origin") or {}
                if origin.get("kind") == "notice" and origin.get("source") == "autopilot:queue_starvation":
                    try:
                        hitl.close_item(sr, notice["id"], reason=close_reason, by="autopilot")
                    except hitl.HitlError:
                        continue
                    out["closed_questions"].append({"id": notice["id"], "reason": close_reason})
        return
    out["starvation"] = evt
    if items is not None:
        for notice in hitl.list_items(sr, status="open", include_notices=True):
            origin = notice.get("origin") or {}
            if origin.get("kind") == "notice" and origin.get("source") == "autopilot:queue_starvation":
                try:
                    hitl.close_item(sr, notice["id"], reason="superseded", by="autopilot")
                except hitl.HitlError:
                    continue
                out["closed_questions"].append({"id": notice["id"], "reason": "superseded"})
        skipped_text = (
            ", ".join(f"{k}={v}" for k, v in sorted(evt["skipped_reasons"].items()))
            if isinstance(evt.get("skipped_reasons"), dict) and evt["skipped_reasons"]
            else "none"
        )
        startable = evt.get("startable_count", evt["ready_count"])
        items.post_notice(
            hitl_type="triage_decision",
            title=f"Queue starvation: {startable} ready item(s) idle for {evt['duration_min']:.0f} min",
            body=(
                f"Autopilot observed {startable} ready auto-start item(s) with admission open, "
                f"0 running background runs, and no active maintenance for {evt['duration_min']:.1f} min "
                f"(threshold {evt['threshold_min']:.0f} min).\n"
                f"Blocked by manual: {evt['blocked_by_manual']}.\n"
                f"Skipped reasons: {skipped_text}."
            ),
            origin={
                "kind": "notice",
                "source": "autopilot:queue_starvation",
            },
            payload={
                "kind": "notice",
                "source": "autopilot:queue_starvation",
                "ready_count": int(evt["ready_count"]),
                "duration_min": float(evt["duration_min"]),
                "threshold_min": float(evt["threshold_min"]),
                "blocked_by_manual": evt["blocked_by_manual"],
                "skipped_reasons": dict(evt["skipped_reasons"]) if isinstance(evt.get("skipped_reasons"), dict) else {},
            },
        )


def _tick(sr, now, reader, ctx, launcher, intake_ready, intake_start, resolve_repo, sched_cfg,
          intake_repro_pending=None, intake_repro=None, intake_only=None, intake_label=None,
          self_apply=None, accept=None, on_completed=None, ready_reconcile_db=None,
          intake_collect=None, project_root=None,
          intake_prep_pending=None, intake_prep_record=None, repo_branches=None,
          intake_auto_dedup=None, intake_archive_stale=None, intake_split=None,
          available_repos=None, intake_telemetry_triage=None,
          batched_full_suite_runner=None,
          intake_close_nothing_to_do=None, intake_create_cleanups=None,
          intake_mark_stale_decision=None, intake_reconcile_merged=None,
          repo_bootstrap=None) -> dict:
    out: dict[str, Any] = {
        "busy": False, "at": _iso(now), "wake_consumed": 0, "enabled": False,
        "interrupted": [], "held_resumes": [], "manual": [], "cleaned": [], "requeued": [], "reconciled": [], "auto_continued": [], "answered": [], "messages": [], "held_messages": [], "dropped_messages": [], "defaults_applied": [],
        "started": [], "skipped": [], "denials": [], "items_opened": [], "t2_exceptions": [], "reproduced": [], "prepped": [], "auto_deduped": [], "auto_closed": [], "cleanup_followups": [], "stale_decisions": [], "applied": [], "accepted": [],
        "auto_declined": [], "repro_open": [], "closed_questions": [], "expired_notices": [], "archived_suggestions": None,
        "failures_swept": [], "diagnose_started": [], "diagnose_finished": [], "failure_hitl_opened": [], "ops_recovery_opened": [],
        "intake_collect": None, "quota_refreshed": False, "ready_reconcile": None, "reconcile_merged": None, "branch_sync": None,
        "worktree_gc": None, "evolve": None, "active_maintenance": None, "active_self_applies": [],
        "starvation": None, "telemetry_triage": None, "batched_full_suite": None, "maintenance": None,
        "quota_resume": None, "admission": None, "budget": None,
        "phase_timings_ms": {}, "budget_skipped": [], "warnings": [], "errors": []}
    # The job file's QueueDirectories and log paths need these to exist.
    _phase(out, sr, "dirs", lambda: (_private_dir(wake.wake_dir(sr)), _private_dir(ap_dir(sr) / "logs")))
    raw_wake_names = _phase(out, sr, "wake_names", wake.pending_wake_names, sr) or []
    keyed_runs = _phase(out, sr, "wake_runs", wake.pending_runs, sr) or []
    covered_wakes = (
        {name for e in keyed_runs for name in (e.get("wake_names") or ())}
        | {f"run-{e['run_id']}" for e in keyed_runs if e.get("run_id")}
        | {f"send-{e['run_id']}" for e in keyed_runs if e.get("run_id")}
    )
    unkeyed_wake = any(name not in covered_wakes for name in raw_wake_names)
    has_deferred = any(bool(e.get("deferred")) for e in keyed_runs)
    keyed_ids = (
        [e["run_id"] for e in keyed_runs if isinstance(e, dict) and e.get("run_id")]
        if (keyed_runs and not unkeyed_wake and not has_deferred)
        else None
    )
    out["wake_consumed"] = _phase(out, sr, "wake", wake.consume, sr) or 0
    try:
        cfg = autopilot_config.load(sr)
    except autopilot_config.AutopilotConfigError as exc:
        out["warnings"].append(str(exc))
        cfg = {**autopilot_config.DEFAULTS, "enabled": False, "suggestion_archive_ttl_days": None}
    out["enabled"] = bool(cfg.get("enabled"))
    raw_sync_budget = cfg.get("tick_sync_budget_sec", 45)
    sync_budget_s: float | None = (
        float(raw_sync_budget)
        if isinstance(raw_sync_budget, (int, float))
        and not isinstance(raw_sync_budget, bool)
        and raw_sync_budget > 0
        else None
    )
    sync_elapsed_s = 0.0

    def _sync_phase(name: str, fn: Callable[..., Any], *args: Any) -> Any:
        nonlocal sync_elapsed_s
        if sync_budget_s is not None and sync_elapsed_s >= sync_budget_s:
            msg = f"{name}: skipped (budget_exceeded: {sync_elapsed_s:.1f}s >= {sync_budget_s:.1f}s)"
            out["warnings"].append(msg)
            out["budget_skipped"].append(name)
            _log(sr, "phase_skipped_budget", phase=name, elapsed_s=round(sync_elapsed_s, 3), budget_s=sync_budget_s)
            return None
        t0 = time.monotonic()
        try:
            return _phase(out, sr, name, fn, *args)
        finally:
            sync_elapsed_s += max(0.0, time.monotonic() - t0)

    store = items = None
    if out["enabled"]:
        try:
            store = RunStore(default_db_path(sr))
            items = _Items(sr, ctx, now, intake_label)
        except Exception as exc:  # noqa: BLE001
            out["errors"].append({"phase": "run_store", "error": f"{type(exc).__name__}: {exc}"})
            out["enabled"] = False
            _escalate_tick_error(sr, "run_store", exc, out=out, now=now)
    if out["enabled"]:
        _phase(out, sr, "liveness", _check_liveness, store, now, reader, out)
        _phase(out, sr, "settle_messages", _settle_messages, sr, store, out)
    _phase(out, sr, "defaults", _apply_defaults, sr, ctx, now, out)
    _phase(out, sr, "expire_notices", _expire_notices, sr, cfg, now, out)
    if out["enabled"]:
        _phase(out, sr, "external_wait_timers", _external_wait_timers, sr, store, now, out)
        if not intake_only:
            _phase(out, sr, "external_wait_poll", _external_wait_poll, sr, store, now, out, project_root)
        ok_answers = _phase(out, sr, "answers", _answered_waits, sr, store, out, keyed_ids)
        ew_settled = bool(
            (out.get("external_wait_timers") or {}).get("expired")
            or (out.get("external_wait_poll") or {}).get("resolved")
        )
        ew_target_ids = None if ew_settled else keyed_ids
        ok_external = _phase(out, sr, "external_answers", _answered_external_waits, sr, store, out, ew_target_ids)
        ok_questions = _phase(out, sr, "questions", _answered_questions, sr, store, items, out, keyed_ids)
        ok_rework = _phase(out, sr, "h4_rework", _answered_h4_rework, sr, store, cfg, out, now, resolve_repo, keyed_ids)
        ok_messages = _phase(out, sr, "messages", _messages, sr, store, out, keyed_ids)
        ok_interrupted = _phase(out, sr, "interrupted", _interrupted, sr, store, items, cfg, out, sched_cfg, now)
        if keyed_runs and ok_answers and ok_external and ok_questions and ok_rework and ok_messages and ok_interrupted:
            _phase(out, sr, "consume_wake_runs", _consume_handled_wakes, sr, store, keyed_runs)
        _phase(out, sr, "transient_retries", _transient_retries, sr, store, cfg, now, out)
        if not intake_only:
            _phase(out, sr, "intake_collect", _intake_collect, sr, cfg, now, out, intake_collect)
            _phase(out, sr, "auto_dedup", _auto_dedup, sr, items, out, intake_auto_dedup)
            _sync_phase("telemetry_triage", _telemetry_triage_phase, sr, cfg, items, now, out, intake_telemetry_triage)
            _phase(out, sr, "archive_stale_suggestions", _archive_stale_suggestions, cfg, now, out, intake_archive_stale)
        adm_enabled = bool((cfg.get("admission") or {}).get("enabled", True))
        decision = _phase(out, sr, "admission", lambda: admission.check(
            "background", state_root=sr, config=cfg, reader=reader, record=True, now=now))
        if decision is not None:
            out["admission"] = _admission_payload(adm_enabled, decision)
        if decision is not None and decision.admit and sched_cfg is None:
            try:
                import quota_runs
                sched_cfg = quota_runs.load_config()
            except Exception as exc:  # noqa: BLE001 - quota resumes are skipped, the rest goes on
                out["warnings"].append(f"scheduling config unusable: {exc}")
        if decision is not None and decision.admit:
            _phase(out, sr, "quota_refresh", _quota_refresh, sr, sched_cfg, now, out)
        quota_cap = (_phase(out, sr, "quota_cap", _background_quota_cap, sr, cfg, sched_cfg, now)
                     if decision is not None and decision.admit else None)
        sizing_readings = (
            (decision.readings if decision is not None else {})
            if (adm_enabled or not slot_sizing.any_auto(cfg))
            else (_phase(out, sr, "slot_readings", admission.read_readings, sr, reader) or {})
        )
        sizing_snap = _phase(out, sr, "slot_sizing", _record_slot_sizing, sr, store, cfg, decision, now, reader,
                             intake_ready, resolve_repo, quota_cap, sizing_readings)

        def _compute_tick_budget() -> dict[str, Any]:
            bg_limit_eff = slot_sizing.limit(
                "background", state_root=sr, config=cfg, readings=sizing_readings, quota_cap=quota_cap
            )
            bg_running_now = store.count("background")
            tick_sa_active = _read_active_self_applies(sr, now=now, reader=reader)
            tick_sa_live = sum(1 for m in tick_sa_active if m.get("alive") is not False)
            tick_fs_active = _read_active_batched_full_suites(sr, now=now)
            return _compute_budget(
                cfg,
                bg_limit=bg_limit_eff,
                bg_running=bg_running_now,
                self_apply_count=tick_sa_live,
                full_suite_count=len(tick_fs_active),
            )

        tick_budget = _phase(out, sr, "budget", _compute_tick_budget)
        out["budget"] = tick_budget
        if decision is not None and isinstance(out.get("admission"), dict):
            out["admission"]["state"] = _admission_state(out["admission"], tick_budget)
        launch_ctx: _Ctx | None = None
        if decision is not None and decision.admit:
            c = _Ctx(sr, store, cfg, items, ctx, launcher or default_launcher(sr), intake_start, resolve_repo,
                     intake_ready, sched_cfg, now, out, intake_repro_pending, intake_only, project_root,
                     intake_prep_pending, repo_branches, available_repos, decision_db=ready_reconcile_db,
                     repo_bootstrap=repo_bootstrap)
            launch_ctx = c
            c.readings = sizing_readings
            c.quota_cap = quota_cap
            c.ready_items_once = (sizing_snap or {}).get("ready_items")
            c.max_background_slots = decision.max_background_slots
            if isinstance(tick_budget, dict):
                sa_max = int(((cfg.get("self_apply") or {}).get("max_parallel") or 3))
                if _is_heavy_throttle(out.get("admission"), decision=decision):
                    sa_max = min(sa_max, 1)
                sa_waiting = sum(
                    1 for r in _rows(store, "ready")
                    if _ap(_sa(r)).get("phase") == "self_apply_waiting"
                    and _ap(_sa(r)).get("custody") not in ("releasing", "released", "abandoned", "stopped")
                )
                sa_reserve = min(sa_waiting, max(0, sa_max - int(tick_budget["self_apply"]))) * WEIGHT_SELF_APPLY
                c.weight_budget_bg_cap = int(tick_budget["bg"]) + max(0, int(tick_budget["available"]) - sa_reserve)
            _phase(out, sr, "pool_model_retries", _pool_model_retries, sr, store, cfg, sched_cfg, now, out)
            _phase(out, sr, "quota_resume", _quota_resume, c)
            _phase(out, sr, "queued", lambda: [_launch_row(c, r) for r in _rows(store, "queued")])
            if intake_only:
                _phase(out, sr, "new_work", _new_background, c)
            else:
                _phase(out, sr, "new_work", _new_fair_work, c)
            _refresh_out_budget(
                out,
                bg_running=store.count("background") + int(c.reserved.get("background") or 0),
            )
        elif intake_only:
            out["warnings"].append(f"{intake_only} not started: admission is closed")
            out["skipped"].append({"item": intake_only, "reason": "admission_closed"})
        _phase(out, sr, "finished", _finished, sr, store, items, out, intake_repro, self_apply, accept, sched_cfg, now, on_completed, intake_prep_record, resolve_repo, intake_auto_dedup, cfg, reader,
               intake_close_nothing_to_do, intake_create_cleanups, intake_mark_stale_decision)
        _phase(out, sr, "settle_repro", _settle_repro, sr, store, items, out, intake_repro_pending, intake_repro)
        _phase(out, sr, "environment", _environment_items, sr, items, sched_cfg, now, out)
        _phase(out, sr, "denial_summary", _denial_summary, sr, items, out)
        opened_ids_this_tick = {x["id"] for x in items.opened if isinstance(x, dict) and x.get("id")}
        _phase(out, sr, "obsolete", _close_obsolete, sr, store, out, resolve_repo, opened_ids_this_tick)
        _phase(out, sr, "reconcile_stalls", _reconcile_historical_stalls, sr, store, cfg, out, now,
               resolve_repo, opened_ids_this_tick)
        _phase(out, sr, "cleanup", _cleanup, sr, store, out)
        _phase(out, sr, "diagnose_finished", _diagnose_finished, sr, store, items, cfg, out, now,
               intake_repro, intake_split, sched_cfg)
        if not intake_only:
            _phase(out, sr, "sweep_failures", _sweep_unhandled_failures, sr, store, cfg, out, now,
                   intake_prep_pending)
            if decision is not None and decision.admit:
                c_diag = _Ctx(sr, store, cfg, items, ctx, launcher or default_launcher(sr), intake_start, resolve_repo,
                              intake_ready, sched_cfg, now, out, intake_repro_pending, intake_only, project_root,
                              intake_prep_pending, repo_branches, intake_repro=intake_repro)
                c_diag.readings = sizing_readings
                c_diag.quota_cap = quota_cap
                c_diag.max_background_slots = decision.max_background_slots
                if isinstance(out.get("budget"), dict):
                    c_diag.weight_budget_bg_cap = store.count("background") + int(out["budget"]["available"])
                _phase(out, sr, "new_diagnose", _new_diagnose, c_diag)
                _refresh_out_budget(
                    out,
                    bg_running=store.count("background")
                    + int((launch_ctx.reserved.get("background") if launch_ctx is not None else 0) or 0),
                )
            else:
                _phase(
                    out, sr, "diagnose_wait_cap",
                    lambda: _advance_diagnose_wait_cap(
                        sr, cfg, out, now, store, ctx, intake_repro=intake_repro,
                    ),
                )
        _sync_phase("ready_reconcile", _ready_reconcile_phase, sr, cfg, now, out, ready_reconcile_db, resolve_repo)
        _phase(out, sr, "reconcile_merged", _reconcile_merged_phase, sr, cfg, now, out, store, resolve_repo, intake_reconcile_merged)
        if not intake_only:
            _phase(
                out, sr, "stranded_recovery",
                lambda: _recover_stranded_ready_runs(
                    sr, store, items, cfg, out, now,
                    self_apply=self_apply, resolve_repo=resolve_repo,
                    ready_reconcile_db=ready_reconcile_db, on_completed=on_completed,
                    admit=bool(decision is not None and decision.admit),
                    reader=reader,
                ),
            )
        _phase(out, sr, "sync_completed", _sync_completed_phase, sr, cfg, store, now, out, ready_reconcile_db)
        _sync_phase("branch_sync", _branch_sync_phase, sr, cfg, now, out)
        _sync_phase("worktree_gc", _worktree_gc_phase, sr, cfg, now, out, ready_reconcile_db, project_root)
        if not intake_only and decision is not None and decision.admit:
            _phase(
                out, sr, "batched_full_suite",
                lambda: _batched_full_suite_phase(
                    sr, cfg, store, now, out,
                    admit=True,
                    resolve_repo=resolve_repo,
                    project_root=project_root,
                    available_repos=available_repos,
                    ready_reconcile_db=ready_reconcile_db,
                    runner=batched_full_suite_runner,
                ),
            )
        if not intake_only:
            _sync_phase("evolve", _evolve_phase, sr, store, cfg, decision, now, out, ready_reconcile_db)
        _phase(out, sr, "sysmon", lambda: _sysmon_phase(sr, store, out["admission"], now, out, reader=reader, cfg=cfg))
        _phase(out, sr, "prune", _prune, sr, store, now, out)
        cached_ready = (
            launch_ctx.observed_ready_items
            if launch_ctx is not None and launch_ctx.observed_ready_items is not None
            else (sizing_snap or {}).get("ready_items")
        )
        _phase(out, sr, "starvation", _check_starvation, sr, store, items, cfg, decision,
               intake_ready, intake_only, reader, now, out, cached_ready)
        if not intake_only:
            _phase(out, sr, "maintenance", _maintenance_phase, sr, store, cfg, decision, quota_cap, now, out, project_root)
        out["items_opened"] = items.opened
        if decision is not None:
            def _record_scheduling_history() -> None:
                slot_info = dict((sizing_snap or {}).get("slot_sizing") or {})
                bg_detail = slot_info.get("background")
                if (
                    isinstance(bg_detail, dict)
                    and bg_detail.get("mode") == "fixed"
                    and launch_ctx is not None
                    and launch_ctx.observed_background_startable is not None
                ):
                    bg_detail = dict(bg_detail)
                    bg_detail["waiting"] = int(bg_detail.get("waiting") or 0) + launch_ctx.observed_background_startable
                    slot_info["background"] = bg_detail
                hist_rec = scheduling_history.build_record(
                    now=now,
                    readings=sizing_readings,
                    admission_enabled=adm_enabled,
                    admit=decision.admit,
                    reasons=decision.reasons,
                    early_pressure=(sizing_snap or {}).get("early_pressure") or [],
                    slot_sizing_info=slot_info,
                    started=len(out["started"]),
                    skipped=len(out["skipped"]),
                    quota_cap=quota_cap,
                    level=decision.level,
                    throttle_reasons=decision.throttle_reasons,
                    throttle_severity=decision.throttle_severity,
                )
                scheduling_history.append_record(sr, hist_rec)

            _phase(out, sr, "scheduling_history", _record_scheduling_history)
    if intake_only and not out["enabled"]:
        out["skipped"].append({"item": intake_only, "reason": "autopilot_disabled"})
    _handle_phase_errors(sr, out, now, notify_ctx=ctx)
    try:
        out["flushed"] = hitl.flush(sr, **ctx)
    except Exception as exc:  # noqa: BLE001
        out["warnings"].append(f"hitl flush failed: {type(exc).__name__}: {exc}")
    _log(sr, "tick_timings", phase_timings_ms=out["phase_timings_ms"], budget_skipped=out["budget_skipped"])
    _phase(out, sr, "last_tick", lambda: _write_private(last_tick_path(sr), json.dumps(
        {"at": out["at"], "enabled": out["enabled"], "admission": out["admission"],
         "budget": out["budget"], "phase_timings_ms": out["phase_timings_ms"],
         "budget_skipped": out["budget_skipped"],
         "started": len(out["started"]), "interrupted": len(out["interrupted"]),
         "warnings": out["warnings"], "errors": out["errors"]})))
    return out


# -- run control (`run send|stop|retry`) ----------------------------------------------------------

RETRY_FROM = ("failed", "manual", "interrupted")


def _control_row(sr: Path, run_id: str) -> tuple[RunStore, dict]:
    db = default_db_path(sr)
    row = RunStore(db, read_only=True).get_run(run_id) if db.is_file() else None
    if row is None:
        raise AutopilotError(f"no run {run_id}", "usage")
    if row.get("kind") not in ("background", "scheduled"):
        raise AutopilotError(f"{run_id} is a {row.get('kind')} run; only background and scheduled runs are controlled here",
                             "usage")
    return RunStore(db), row


def send(state_root: Path | str, run_id: str, text: str) -> dict:
    """Queue a free-text message for a run, or re-queue a settled (`done`/`ready`) run for follow-up.

    Never touches a live or unverifiable process on a settled run. Accepted while the run is queued,
    running, waiting (not on a person), interrupted, ready, manual, or `done` (when a resumable
    session and intact worktree exist). Refused: a `failed` run, an abandoned/released run, a `done`
    run without a resumable session/worktree, a run waiting on a person (answer via `hitl answer`),
    and a stopped/settled run whose worktree is missing/moved or whose process is live/unverifiable.
    """
    sr = Path(state_root)
    if not text.strip():
        raise AutopilotError("--text is empty", "usage")
    store, row = _control_row(sr, run_id)
    sa = _sa(row)
    ap = _ap(sa)
    custody = ap.get("custody")
    if custody in ("abandoned", "releasing", "released"):
        raise AutopilotError(f"{run_id} is {custody}; cannot send a follow-up message", "invalid")
    if row["status"] == "failed":
        raise AutopilotError(f"{run_id} is {row['status']}; a finished run takes no message", "invalid")
    if row["status"] == "done":
        if not _session(row) or not row.get("worktree"):
            raise AutopilotError(f"{run_id} is {row['status']}; a finished run takes no message", "invalid")
        if _effective_liveness(row) != "exited":
            raise AutopilotError(
                f"{run_id} process is live or unverifiable; cannot send follow-up", "invalid"
            )
    if ap.get("self_apply_pending"):
        raise AutopilotError(
            f"{run_id} has a detached self-apply in progress; wait for it to finish before sending a follow-up",
            "invalid",
        )
    if row["status"] == "ready" and _effective_liveness(row) != "exited":
        raise AutopilotError(
            f"{run_id} process is live or unverifiable; cannot send follow-up", "invalid"
        )
    if row["status"] == "waiting" and row.get("wait_reason") == "human":
        raise AutopilotError(f"{run_id} is waiting on a person; answer its HITL item with `hitl answer`",
                             "invalid")
    if row["status"] == "waiting" and row.get("wait_reason") == EXTERNAL_WAIT_REASON:
        raise AutopilotError(
            f"{run_id} is waiting on an external callback; resolve or cancel its wait with `delivery.py wait`",
            "invalid",
        )
    if row["status"] in ("waiting", "interrupted", "ready", "manual", "done") and _head_code(row):
        raise AutopilotError(f"{run_id} cannot be resumed: its worktree is missing or off its branch "
                             f"({_head_code(row)})", "invalid")
    adopted = {str(p) for p in (ap.get("delivering") or [])} if row.get("pid") else set()
    msg_path, key, duplicate = wake.write_inbox_message(
        sr, run_id, text, deduplicate=True, adopted=adopted,
    )

    def _rollback_msg() -> None:
        if not duplicate:
            try:
                msg_path.unlink()
            except OSError:
                pass

    if row["status"] == "done":
        msgs = _queued_messages(sr, run_id)
        ap["follow_up"] = True
        ap["follow_up_count"] = int(ap.get("follow_up_count") or 0) + 1
        ap.pop("processed", None)
        ap.pop("denials_gate_raised", None)
        ap.pop("hold_messages", None)
        ap.pop("save", None)
        ap.pop("cleaned", None)
        ap.pop("accepted", None)
        ap.pop("pre_review", None)
        ap.pop("review", None)
        ap.pop("reviews", None)
        ap.pop("auto_accept", None)
        ap.pop("auto_continue_not_resumable", None)
        ap["resume"] = {
            "prompt_file": _prompt_file(sr, f"{run_id}-followup", _resume_text(ap, *(t for _p, t in msgs))),
            "reason": "follow_up",
            "messages": [str(p) for p, _t in msgs],
        }
        if not store.transition(run_id, ["done"], "queued", wait_reason=None, resume_after=None,
                                error_code=None, error_detail=None, retryable=False, start_args=sa,
                                exclude_custody=("abandoned", "releasing", "released")):
            _rollback_msg()
            raise AutopilotError(f"{run_id} changed while queuing follow-up; look again", "invalid")
        wake.drop(sr, f"send-{run_id}")
        wake.drop_run(sr, run_id, token=key, source="run_send", wake_name=f"send-{run_id}")
        return {
            "run_id": run_id,
            "status": "queued",
            "from": "done",
            "mode": "follow_up",
            "session_id": _session(row),
            "worktree": row.get("worktree"),
            "queued": True,
            "duplicate": duplicate,
            "key": key,
            "note": "follow-up queued; delivered by the next tick",
        }

    if row["status"] == "ready":
        if not store.mark_ready_follow_up(run_id):
            _rollback_msg()
            raise AutopilotError(f"{run_id} changed state while queuing follow-up; look again", "invalid")
        wake.drop(sr, f"send-{run_id}")
        wake.drop_run(sr, run_id, token=key, source="run_send", wake_name=f"send-{run_id}")
        return {
            "run_id": run_id,
            "status": "ready",
            "mode": "follow_up",
            "session_id": _session(row),
            "worktree": row.get("worktree"),
            "queued": True,
            "duplicate": duplicate,
            "key": key,
            "note": "queued; delivered by the next tick",
        }

    wake.drop(sr, f"send-{run_id}")
    wake.drop_run(sr, run_id, token=key, source="run_send", wake_name=f"send-{run_id}")

    if ap.get("hold_messages"):
        note = ("queued but held after a failed delivery; `run retry` (manual or interrupted runs) or the "
                "next resume delivers it")
    elif row["status"] in ("queued", "running"):
        note = "queued; delivered by the tick after the run stops"
    else:
        note = "queued; delivered by the next tick"
    return {"run_id": run_id, "status": row["status"], "queued": True, "duplicate": duplicate, "key": key,
            "note": note}


def _worktree_is_gone_or_clean(row: dict, ap: dict) -> bool:
    """True when the run's old worktree directory is missing or holds zero unsaved commits/files."""
    wt = row.get("worktree")
    if not wt or not Path(wt).exists():
        return True
    if _is_plain_workspace(row, ap):
        try:
            entries = [p.name for p in Path(wt).iterdir() if p.name != run_outcome.RESULT_FILE]
        except OSError:
            return False
        return not entries
    report = _work_report(row, ap)
    return bool(report is not None and report["commits"] == 0 and report["files"] == 0)


def retry(state_root: Path | str, run_id: str, *, intake_item: dict | None = None) -> dict:
    """Re-queue a failed, manual or interrupted run; the tick resumes it (admission and slots apply).

    A run that never started its session is started again. Quota `attempts` are untouched; a run the
    crash-resume cap sent to manual (`resume_attempts`) gets that crash budget back, since a person
    asked for another go. Queued messages go along in the resume prompt. A run whose process is
    live or unverifiable is refused (one writer per session). If `intake_item` updated `repos` or `branch` and
    the old worktree is gone or clean, the run refreshes from the intake item and prepares a new workspace.
    """
    sr = Path(state_root)
    store, row = _control_row(sr, run_id)
    if row["status"] not in RETRY_FROM:
        raise AutopilotError(f"{run_id} is {row['status']}; retry takes a run that is "
                             f"{', '.join(RETRY_FROM)}", "invalid")
    sa = _sa(row)
    ap = _ap(sa)
    if ap.get("custody") in ("abandoned", "releasing", "released"):
        raise AutopilotError(f"{run_id} is {ap['custody']}; cannot retry", "invalid")
    lstate = _effective_liveness(row)
    if lstate == "live":
        raise AutopilotError(f"{run_id} still has a live process; `run stop` it first", "invalid")
    if lstate == "unverifiable":
        raise AutopilotError(f"{run_id} process liveness is unverifiable; refusing autonomous retry", "invalid")
    if ap.get("repro_done"):  # its result is on the item and its clone is gone
        ref = ap["repro"].get("alias") or ap["repro"]["id"]
        raise AutopilotError(f"{run_id} was the repro attempt of {ref}, whose result is already recorded; allow "
                             f"another with `work-item edit {ref} --review --note … --by <who>`", "invalid")
    refreshed = False
    extra_fields: dict[str, Any] = {}
    if isinstance(ap.get("item"), dict) and isinstance(intake_item, dict):
        old_item = ap["item"]
        old_repos = list(old_item.get("repos") or [])
        new_repos = list(intake_item.get("repos") or [])
        old_branch = old_item.get("branch")
        new_branch = intake_item.get("branch")
        if new_repos != old_repos or new_branch != old_branch:
            if not _worktree_is_gone_or_clean(row, ap):
                raise AutopilotError(
                    f"{run_id} has unsaved work or an unreadable directory at {row.get('worktree')}; "
                    "save and remove it before retrying with updated repos/branch",
                    "invalid",
                )
            if _inside(sr, row.get("worktree")) and Path(row["worktree"]).exists():
                shutil.rmtree(row["worktree"], ignore_errors=True)
                if Path(row["worktree"]).exists():
                    raise AutopilotError(f"{run_id} could not remove clean worktree {row['worktree']}", "invalid")
            old_item["repos"] = new_repos
            if new_branch:
                old_item["branch"] = new_branch
            else:
                old_item.pop("branch", None)
            if "summary" in intake_item:
                if intake_item.get("summary") is not None:
                    old_item["summary"] = intake_item["summary"]
                else:
                    old_item.pop("summary", None)
            if intake_item.get("requirement_branches"):
                old_item["requirement_branches"] = list(intake_item["requirement_branches"])
            else:
                old_item.pop("requirement_branches", None)
            if intake_item.get("answers") is not None:
                old_item["answers"] = intake_item["answers"]
            for key in ("cwd", "plain_directory", "directory_id", "session_id"):
                sa.pop(key, None)
            for key in ("resume", "repo", "repos", "clone", "base", "cleaned"):
                ap.pop(key, None)
            ap["already_linked"] = intake_item.get("status") in ("in_progress", "verifying", "linked")
            extra_fields = {"worktree": None, "branch": None, "session_id": None}
            refreshed = True
    answered_to_consume: str | None = None
    if (not refreshed and row.get("error_code") in ("model_not_found", "pool_disabled")
            and not sa.get("pinned_pool")):
        answered = _take_answer(sr, row)
        msgs = _queued_messages(sr, run_id)
        restart_prompt = _build_restart_prompt(
            sr, row, sa, ap, suffix="retry-restart", extra_parts=[t for _p, t in msgs],
        )
        _, clear_fields = _unbind_pool(row, sa)
        if restart_prompt:
            ap["resume"] = {
                "prompt_file": restart_prompt,
                "reason": "restart",
                "auto_continue": True,
                **({"messages": [str(p) for p, _t in msgs]} if msgs else {}),
            }
            if answered:
                answered_to_consume = answered["id"]
        else:
            ap.pop("resume", None)
        extra_fields.update(clear_fields)
    # Only a recorded session can be resumed; a host whose agent exited before any session
    # (a launch failure) has nothing to resume, so the tick starts the run again.
    if not refreshed and (row.get("session_id") or sa.get("session_id")) and "session_id" not in extra_fields:
        answered = _take_answer(sr, row)  # an answer no tick has picked up yet goes along
        msgs = _queued_messages(sr, run_id)
        if answered:
            answered_to_consume = answered["id"]
        ap["resume"] = {"prompt_file": _prompt_file(sr, f"{run_id}-retry",
                                                    _resume_text(ap, RESUME_PREAMBLE, *(t for _p, t in msgs))),
                        "reason": "retry", **({"messages": [str(p) for p, _t in msgs]} if msgs else {})}
    if row.get("error_code") == "resume_attempts":
        ap["crash_attempts"] = 0
    ap.pop("processed", None)
    ap.pop("denials_gate_raised", None)
    ap.pop("hold_messages", None)
    ap.pop("save", None)  # a kept folder may be saved when the run ends manual again
    ap.pop("accepted", None)
    ap.pop("pre_review", None)
    ap.pop("review", None)
    ap.pop("reviews", None)
    ap.pop("auto_accept", None)
    ap.pop("auto_continue_not_resumable", None)
    if not store.transition(run_id, [row["status"]], "queued", wait_reason=None, resume_after=None,
                            error_code=None, error_detail=None, retryable=False, start_args=sa,
                            exclude_custody=("abandoned", "releasing", "released"), **extra_fields):
        raise AutopilotError(f"{run_id} changed while retrying; look again", "invalid")
    if answered_to_consume:
        hitl.mark_consumed(sr, answered_to_consume)
    wake.drop(sr, f"retry-{run_id}")
    is_resume = "resume" in ap and ap["resume"].get("reason") != "restart"
    return {"run_id": run_id, "from": row["status"], "status": "queued", "resume": is_resume,
            **({"refreshed": True} if refreshed else {})}


def _identity(pid: Any, started_at: Any) -> str:
    """Whether `pid` is the recorded process: 'gone', 'ours' or 'unknown'."""
    return liveness.process_identity(pid, started_at)


def _signal(pid: int, sig: int) -> bool:
    """Signal the process group when `pid` leads its own session, else just the process."""
    return liveness.signal_process(pid, sig)


def _recorded(row: dict) -> list[tuple[int, Any]]:
    """The agent process recorded on the row (excluding the launcher's own pid)."""
    return liveness.recorded_agent_pids(row)


def _wait_and_cleanup_launcher(store: RunStore, run_id: str, grace: float) -> tuple[list[int], list[int]]:
    """Wait briefly for a verified launcher process to exit after stop, terminating it if it lingers."""
    return liveness.wait_and_cleanup_launcher(
        store, run_id, grace, identity_fn=_identity, signal_fn=_signal
    )


def stop(state_root: Path | str, run_id: str, *, grace: float = 5.0) -> dict:
    """Stop a running run: mark it `manual` (code `stopped`), then SIGTERM its verified processes.

    A recorded process whose identity cannot be checked (no recorded or readable start time) is
    not guessed at: the row stays `running`, records `custody = "stop_unknown"` without claiming
    exit, and the result says why (`stopped: false`). Otherwise the row changes first, recording
    `custody = "stopped"`, so the launcher's own end-state write finds it no longer `running`
    (and the launcher kills the agent group it has just spawned when its pid write is refused); the
    row is then re-read for an agent pid recorded in the meantime. After agent processes exit, any
    lingering verified launcher process is waited on briefly and signalled if still live so an
    immediate `run release` succeeds without a race. SIGKILL follows after `grace` seconds for any
    process still ours. A run that is not running is a no-op.
    """
    sr = Path(state_root)
    store, row = _control_row(sr, run_id)
    if row["status"] != "running":
        return {"run_id": run_id, "stopped": False, "status": row["status"],
                "custody": _ap(_sa(row)).get("custody"),
                "message": f"{run_id} is {row['status']}, not running; nothing to stop"}
    states = {(p, t): _identity(p, t) for p, t in _recorded(row)}
    unknown = sorted({p for (p, _t), st in states.items() if st == "unknown"})
    if unknown:
        store.merge_autopilot(run_id, _ap(_sa(row)).get("nonce"), custody="stop_unknown")
        return {"run_id": run_id, "stopped": False, "status": "running", "custody": "stop_unknown",
                "unverified": unknown,
                "message": f"cannot verify process {unknown} (no readable start time); the run was left as it is"}
    sa = _sa(row)
    ap = _ap(sa)
    ap["processed"] = "manual"  # the tick must not open a manual-run item for a stop the owner asked for
    ap["custody"] = "stopped"
    ap["stopped_at"] = _iso(_utcnow())
    if not store.transition(run_id, ["running"], "manual", error_code="stopped", error_detail="stopped by run stop",
                            wait_reason=None, resume_after=None, start_args=sa):
        return {"run_id": run_id, "stopped": False, "status": (store.get_run(run_id) or {}).get("status"),
                "message": f"{run_id} changed state while stopping; look again"}
    signalled, killed, launcher_signalled, launcher_killed, _all_exited = liveness.stop_verified_processes(
        store, run_id, states, grace, identity_fn=_identity, signal_fn=_signal
    )
    return {
        "run_id": run_id, "stopped": True, "status": "manual", "error_code": "stopped",
        "custody": "stopped", "signalled": signalled, "killed": killed,
        **({"launcher_signalled": launcher_signalled} if launcher_signalled else {}),
        **({"launcher_killed": launcher_killed} if launcher_killed else {}),
    }


def abandon(state_root: Path | str, run_id: str, *, reason: str = "", now: dt.datetime | None = None) -> dict:
    """Fence a run assignment as `abandoned` (`status="manual"`) without killing any process or claiming exit.

    Refuses if the run is already finished (`done`, `ready`, `failed`) or `released`.
    """
    sr = Path(state_root)
    store, row = _control_row(sr, run_id)
    sa = _sa(row)
    ap = _ap(sa)
    custody = ap.get("custody")
    if custody in ("releasing", "released") or row["status"] in ("done", "ready", "failed"):
        raise AutopilotError(
            f"{run_id} is {custody or row['status']}; cannot abandon a finished or released run",
            "invalid",
        )
    if custody == "abandoned" and row["status"] == "manual":
        return {
            "run_id": run_id,
            "abandoned": True,
            "already_abandoned": True,
            "from": "manual",
            "status": "manual",
            "custody": "abandoned",
            "reason": ap.get("abandon_reason"),
            "abandoned_at": ap.get("abandoned_at"),
        }
    ts = _iso(now or _utcnow())
    reason_text = reason.strip() if isinstance(reason, str) else ""
    prev = row["status"]
    ap["custody"] = "abandoned"
    ap["abandoned_at"] = ts
    ap["processed"] = "manual"
    if reason_text:
        ap["abandon_reason"] = reason_text
    if prev == "waiting":
        ok = store.mark_manual(
            run_id, "waiting", wait_reason=None, resume_after=None,
            error_code="abandoned", error_detail="abandoned", start_args=sa,
            exclude_custody=("releasing", "released"),
        )
    else:
        ok = store.transition(
            run_id, [prev], "manual", wait_reason=None, resume_after=None,
            error_code="abandoned", error_detail="abandoned", start_args=sa,
            exclude_custody=("releasing", "released"),
        )
    if not ok:
        raise AutopilotError(f"{run_id} changed state while abandoning; look again", "invalid")
    return {
        "run_id": run_id,
        "abandoned": True,
        "already_abandoned": False,
        "from": prev,
        "status": "manual",
        "custody": "abandoned",
        "reason": reason_text or None,
        "abandoned_at": ts,
    }


def release(state_root: Path | str, run_id: str, *, now: dt.datetime | None = None, reader: Any = None) -> dict:
    """Post-settlement cleanup for a finished, settled, or abandoned run.

    Verifies `check_process() == "exited"` first (refuses with `live_or_unverifiable` otherwise),
    atomically fences custody as `'releasing'` before snapshot save/cleanup, verifies no unsaved work
    or runs snapshot save if the worktree exists (failing closed on git verification errors), marks
    `start_args.autopilot.custody = "released"`, and is idempotent (`already_released`).
    """
    sr = Path(state_root)
    store, row = _control_row(sr, run_id)
    sa = _sa(row)
    ap = _ap(sa)
    prev_custody = ap.get("custody")
    if prev_custody == "released":
        return {
            "run_id": run_id,
            "released": True,
            "already_released": True,
            "status": row["status"],
            "custody": "released",
            "released_at": ap.get("released_at"),
            "save": ap.get("save"),
        }
    if prev_custody == "releasing":
        raise AutopilotError(
            f"{run_id} is already releasing",
            "invalid",
            reason="releasing",
        )
    if ap.get("self_apply_pending"):
        raise AutopilotError(
            f"{run_id} has a detached self-apply in progress; wait for it to finish before releasing",
            "invalid",
            reason="self_apply_pending",
        )
    current_boot = liveness.boot_time(reader)
    recorded_boot = row.get("boot_time")
    launcher = ap.get("launcher") or {}
    for proc_pid, proc_started in ((row.get("pid"), row.get("pid_started_at")),
                                   (launcher.get("pid"), launcher.get("started_at"))):
        if proc_pid and liveness.check_process(
            proc_pid, proc_started, recorded_boot=recorded_boot, current_boot=current_boot
        ) != "exited":
            raise AutopilotError(
                f"{run_id} cannot be released: live_or_unverifiable",
                "live_or_unverifiable",
                reason="live_or_unverifiable",
            )
    expected_status = row["status"]
    if expected_status in ("queued", "running", "waiting", "interrupted"):
        raise AutopilotError(
            f"{run_id} is {expected_status}; only finished, settled, or abandoned runs can be released",
            "invalid",
            reason="not_settled",
        )
    if not store.claim_release(run_id, expected_status):
        fresh = store.get_run(run_id) or {}
        fresh_custody = _ap(_sa(fresh)).get("custody")
        if fresh_custody == "released":
            return {
                "run_id": run_id,
                "released": True,
                "already_released": True,
                "status": fresh.get("status"),
                "custody": "released",
                "released_at": _ap(_sa(fresh)).get("released_at"),
                "save": _ap(_sa(fresh)).get("save"),
            }
        raise AutopilotError(
            f"{run_id} changed state while claiming release ({fresh_custody or fresh.get('status')})",
            "invalid",
            reason="releasing" if fresh_custody == "releasing" else "state_changed",
        )
    ts = _iso(now or _utcnow())
    wt = row.get("worktree")
    brought_back = expected_status in ("ready", "done")
    try:
        if wt and Path(wt).exists():
            entries = _repo_entries(row, ap)
            if _inside(sr, wt) and entries:
                gone = _remove_clone(
                    sr, row, ap, {"warnings": []},
                    lambda: None,
                    episode=f"release:{run_id}",
                    brought_back=brought_back,
                )
                if not gone or (ap.get("save") or {}).get("state") == "kept":
                    reason = (ap.get("save") or {}).get("reason") or "save_failed"
                    raise AutopilotError(
                        f"{run_id}: unsaved work could not be saved ({reason})",
                        "invalid",
                        reason=reason,
                    )
                ap["cleaned"] = True
            elif entries:
                try:
                    save_res = _save_work(row, ap, brought_back=brought_back)
                    ap["save"] = {**save_res, "episode": f"release:{run_id}", "at": ts}
                except Exception as exc:  # noqa: BLE001
                    code = exc.code if isinstance(exc, _SaveError) else "save_failed"
                    raise AutopilotError(
                        f"{run_id}: unsaved work could not be saved ({code})",
                        "invalid",
                        reason=code,
                    ) from exc
            elif os.path.lexists(Path(wt) / ".git"):
                base_sha = ap.get("base")
                obs = run_outcome.verify_observed_handoff(wt, base_sha)
                if obs.get("error") and (obs["error"] != "no_base_sha" or base_sha not in (None, "")):
                    raise AutopilotError(
                        f"{run_id}: git verification failed ({obs['error']})",
                        "invalid",
                        reason=obs["error"],
                    )
                if obs.get("dirty_files"):
                    try:
                        _gd, _common_gd, target_repo = _resolve_worktree_git(Path(wt))
                        save_res = _save_clone_work(run_id, str(target_repo), wt, brought_back=brought_back)
                        ap["save"] = {**save_res, "episode": f"release:{run_id}", "at": ts}
                    except Exception as exc:  # noqa: BLE001
                        code = exc.code if isinstance(exc, _SaveError) else "unsaved_work"
                        raise AutopilotError(
                            f"{run_id}: unsaved work in {wt} could not be saved ({code})",
                            "invalid",
                            reason=code,
                        ) from exc
                else:
                    ap.setdefault("save", {"state": "nothing", "episode": f"release:{run_id}", "at": ts})
            else:
                ap.setdefault("save", {"state": "nothing", "episode": f"release:{run_id}", "at": ts})
        else:
            ap.setdefault("save", {"state": "nothing", "episode": f"release:{run_id}", "at": ts})
        ap["custody"] = "released"
        ap["released_at"] = ts
        ap["phase"] = "settled"
        ap["processed"] = expected_status
        if not store.finish_release(run_id, expected_status, sa):
            raise AutopilotError(
                f"{run_id} changed state while finalizing release",
                "invalid",
                reason="state_changed",
            )
    except Exception:
        store.revert_release(run_id, expected_status, prev_custody)
        raise
    return {
        "run_id": run_id,
        "released": True,
        "already_released": False,
        "status": expected_status,
        "custody": "released",
        "released_at": ts,
        "save": ap.get("save"),
    }


# -- status (read-only) ---------------------------------------------------------------------------


def _save_line(row: dict) -> str | None:
    """Where a run folder's work was saved, or why the folder was kept (`start_args.autopilot.save`)."""
    save = _ap(_sa(row)).get("save") or {}
    if save.get("state") == "saved":
        if save.get("repos"):
            refs_desc = ", ".join(f"{s.get('name') or s.get('repo')}:{s['ref']}" for s in save["repos"])
            return (f"saved ({refs_desc})"
                    + (f"; folder kept: {save['reason']}" if save.get("reason") else ""))
        return (f"saved as {save.get('ref')} (restore: git branch <name> {save.get('ref')})"
                + (f"; folder kept: {save['reason']}" if save.get("reason") else ""))
    if save.get("state") == "kept":
        return f"folder kept: {save.get('reason')}"
    return "nothing to save, folder removed" if save.get("state") == "nothing" else None


def _outcome_line(r: dict) -> str:
    """One line on why a manual run stopped; the questions and the rest are in its `outcome`."""
    o = r["outcome"]
    text = o["summary"] or run_outcome.REASONS.get(r["error_code"] or "", r["error_code"] or "stopped")
    if o.get("error"):
        text += f" {o['error']['message'] or o['error']['code']}"
    return text + (f" ({len(o['needs'])} question(s))" if o["needs"] else "")


def check_answerable(state_root: Path | str, item: dict) -> None:
    """Refuse `answer and continue` while the question is still open when its run cannot go on."""
    run_id = (item.get("origin") or {}).get("run_id")
    _store, row = _control_row(Path(state_root), run_id)
    code = None if row["status"] == "manual" else f"it is {row['status']}"
    code = code or _head_code(row) or (None if _session(row) else "no_session")
    if code:
        raise AutopilotError(f"{run_id} cannot be continued with an answer ({code})", "invalid")


def _safe_env_name(raw: Any) -> tuple[str, str | None]:
    """Validate `env` from environment.json as a single safe filename stem."""
    if raw is None:
        return "local", None
    if not isinstance(raw, str):
        return "", f"ignoring non-string env name {raw!r} in environment.json"
    name = raw.strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name or ".." in name:
        return "", f"ignoring unsafe env name {raw!r} in environment.json"
    return name, None


def _read_plugin_layers(
    sr: Path,
    *,
    project_root: Path | None = None,
    project_config: str | None = None,
) -> tuple[list[plugins.Layer], list[str]]:
    layers: list[plugins.Layer] = []
    warnings: list[str] = []
    env_name = "local"

    # Project layer (read-only) when resolvable from explicit --config / cwd / LOOME_PROJECT_CONFIG.
    raw_proj_explicit = str(project_config or "").strip()
    raw_proj_env = os.environ.get("LOOME_PROJECT_CONFIG", "").strip()
    exp_proj_explicit = os.path.expanduser(raw_proj_explicit) if raw_proj_explicit else ""
    exp_proj_env = os.path.expanduser(raw_proj_env) if raw_proj_env else ""
    if exp_proj_explicit and os.path.islink(exp_proj_explicit):
        warnings.append(f"refusing symlinked project config {raw_proj_explicit}")
    elif not exp_proj_explicit and exp_proj_env and os.path.islink(exp_proj_env):
        warnings.append(f"refusing symlinked project config {raw_proj_env}")
    else:
        import config as delivery_config
        try:
            if exp_proj_explicit:
                proj_cfg = delivery_config.load(explicit=exp_proj_explicit, cwd=project_root)
            elif project_root is not None:
                proj_cfg = delivery_config.load(cwd=project_root)
            else:
                proj_cfg = delivery_config.load()
            if proj_cfg.path is not None and not proj_cfg.path.is_symlink() and proj_cfg.path.is_file():
                pdata = json.loads(proj_cfg.path.read_text(encoding="utf-8"))
                if isinstance(pdata, dict) and "plugins" in pdata:
                    layers.append(plugins.Layer(plugins.PROJECT, str(proj_cfg.path), pdata.get("plugins")))
        except (delivery_config.ConfigError, OSError, ValueError) as exc:
            warnings.append(f"ignoring unreadable project config: {exc}")

    # Machine layer: prefer sr / environment.json; fall back to ~/.loome/local/environment.json only if absent.
    sr_env = sr / "environment.json"
    machine_file: Path | None = None
    if os.path.lexists(sr_env):
        if sr_env.is_symlink():
            warnings.append(f"refusing symlinked environment config {sr_env}")
        elif sr_env.is_file():
            machine_file = sr_env
    else:
        home_env = Path.home() / ".loome" / "local" / "environment.json"
        if not home_env.is_symlink() and home_env.is_file():
            machine_file = home_env

    if machine_file is not None:
        try:
            data = json.loads(machine_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            warnings.append(f"ignoring unreadable machine config {machine_file}: {exc}")
            data = None
        if isinstance(data, dict):
            if "env" in data:
                env_name, env_warn = _safe_env_name(data.get("env"))
                if env_warn:
                    warnings.append(env_warn)
            if "plugins" in data:
                layers.append(plugins.Layer(plugins.MACHINE, str(machine_file), data.get("plugins")))

    # Person layer: only if env_name is valid and stays inside ~/.loome/user/environments/.
    if env_name:
        envs_dir = Path.home() / ".loome" / "user" / "environments"
        person_file = envs_dir / f"{env_name}.json"
        try:
            inside = (
                not envs_dir.is_symlink()
                and not person_file.is_symlink()
                and person_file.is_file()
                and person_file.resolve().is_relative_to(envs_dir.resolve())
            )
        except OSError:
            inside = False
        if inside:
            try:
                pdata = json.loads(person_file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                warnings.append(f"ignoring unreadable environment config {person_file}: {exc}")
                pdata = None
            if isinstance(pdata, dict) and "plugins" in pdata:
                layers.append(plugins.Layer(plugins.PERSON, str(person_file), pdata.get("plugins")))

    return layers, warnings


def _plugin_roots_and_layers(
    sr: Path,
    *,
    project_root: Path | None = None,
    project_config: str | None = None,
) -> tuple[list[tuple[str, Path]], list[plugins.Layer], list[str]]:
    adapters_dir = Path(os.environ.get("LOOME_ADAPTERS_ROOT") or LOOME_ROOT / "adapters")
    plugin_layers, warnings = _read_plugin_layers(sr, project_root=project_root, project_config=project_config)
    plugin_roots: list[tuple[str, Path]] = [("adapters", adapters_dir)]
    for label, pdir in (
        ("user", Path.home() / ".loome" / "user" / "plugins"),
        ("external", Path.home() / ".loome" / "local" / "external"),
    ):
        if not pdir.is_symlink() and pdir.is_dir():
            plugin_roots.append((label, pdir))
    return plugin_roots, plugin_layers, warnings


def _maintenance_phase(
    sr: Path,
    store: RunStore,
    cfg: dict[str, Any],
    decision: admission.Decision | None,
    quota_cap: int | None,
    now: dt.datetime | None,
    out: dict[str, Any],
    project_root: Path | str | Callable[[], Path | str | None] | None = None,
) -> None:
    from types import SimpleNamespace

    mcfg = cfg.get("maintenance") if isinstance(cfg.get("maintenance"), dict) else {}
    if mcfg.get("enabled", True) is False:
        out["maintenance"] = {"enabled": False, "skipped": True, "reason": "disabled"}
        return
    resolved_root: Path | None = None
    if callable(project_root):
        try:
            raw_root = project_root()
            resolved_root = Path(raw_root) if raw_root else None
        except Exception:  # noqa: BLE001 - optional when no project config exists
            resolved_root = None
    elif project_root:
        resolved_root = Path(project_root)

    plugin_roots, plugin_layers, layer_warnings = _plugin_roots_and_layers(sr, project_root=resolved_root)
    res = plugins.load(plugin_roots, plugin_layers)
    load_warnings = list(layer_warnings or [])
    for prob in (getattr(res, "problems", None) or ()):
        msg = str(prob)
        if "providers.orchestration" in msg and "'local'" in msg:
            continue
        load_warnings.append(msg)
    if load_warnings:
        out.setdefault("warnings", []).extend(load_warnings)

    providers = res.providers.get("scheduled_task") or []
    if not providers:
        out["maintenance"] = {
            "enabled": True,
            "providers": 0,
            "ran": [],
            "skipped": [],
            "warnings": load_warnings,
        }
        return

    plugin_configs = {
        pid: dict(getattr(info, "config", None) or {})
        for pid, info in (getattr(res, "plugins", None) or {}).items()
    }
    plugin_degraded = {
        pid: list(getattr(info, "degraded_reasons", None) or ())
        for pid, info in (getattr(res, "plugins", None) or {}).items()
    }
    ctx = SimpleNamespace(
        state_root=sr,
        project_root=resolved_root,
        config=cfg,
        now=now,
        providers=res.providers,
        resolution=res,
        extra={
            "state_root": sr,
            "project_root": resolved_root,
            "now": now,
            "plugin_configs": plugin_configs,
            "plugin_degraded": plugin_degraded,
            "providers": res.providers,
            "resolution": res,
            "maintenance": dict(mcfg),
        },
    )
    admitted = bool(decision.admit) if decision is not None else False
    adm_reasons = list(decision.reasons) if decision is not None else ["admission_unavailable"]
    bg_running = store.count("background", "running") if store is not None else 0
    summary = scheduled_task.run_maintenance_cycle(
        sr,
        providers,
        ctx=ctx,
        now=now,
        admitted=admitted,
        admission_reasons=adm_reasons,
        quota_cap=quota_cap,
        background_running=bg_running,
        yield_when_busy=bool(mcfg.get("yield_when_busy", True)),
        digest_cap=int(mcfg.get("digest_cap", scheduled_task.DEFAULT_DIGEST_CAP)),
        max_per_tick=int(mcfg.get("max_per_tick", scheduled_task.DEFAULT_MAX_PER_TICK)),
        auto_apply_tier1=bool(mcfg.get("auto_apply_tier1", True)),
    )
    summary["enabled"] = True
    summary["warnings"] = load_warnings
    out["maintenance"] = summary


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
            {**{k: r.get(k) for k in ("run_id", "kind", "work_item_ref", "branch", "wait_reason", "error_code")},
             "save": _save_line(r), "outcome": _ap(_sa(r)).get("outcome"),
             **({"accepted": ap["accepted"]} if (ap := _ap(_sa(r))).get("accepted")
                 and r["status"] == "ready" else {}),
             **({"safety_paths": ap["safety_paths"]} if ap.get("safety_paths") else {})})
    used = {k: sum(1 for r in rows if r["status"] == "running" and _slot_kind(r) == k) for k in autopilot_config.DEFAULTS["slots"]}
    adm_enabled = bool((cfg.get("admission") or {}).get("enabled", True))
    sizing_readings = (
        decision.readings
        if (adm_enabled or not slot_sizing.any_auto(cfg))
        else admission.read_readings(sr, reader=reader)
    )
    quota_cap = None
    if slot_sizing.spec("background", cfg)["mode"] == "auto":
        try:
            import quota_runs
            quota_cap = quota_runs.quota_cap(sr, quota_runs.load_config(), now or _utcnow())
        except Exception:  # noqa: BLE001 - status never fails on the optional quota cap
            pass
    sizing = {k: slot_sizing.explain(k, state_root=sr, config=cfg, readings=sizing_readings,
                                     quota_cap=quota_cap) for k in used}
    open_items = hitl.list_items(sr, status="open", include_notices=False)
    open_notices = [i for i in hitl.list_items(sr, status="open") if hitl.is_notice(i)]
    open_ops_recovery = hitl.list_ops_recovery(sr, status="open")
    plugin_roots, plugin_layers, warnings = _plugin_roots_and_layers(sr)
    if cfg.get("models"):
        warnings.append("`models` is set but background runs do not apply it yet")
    plugin_res = plugins.resolve(plugin_roots, plugin_layers)
    try:
        orch_backend = resolve_backend_id(plugin_res, plugin_layers=plugin_layers)
    except OrchestrationError as exc:
        orch_backend = "local"
        warnings.append(str(exc))
    if orch_backend != "local":
        plug = plugin_res.plugins.get(orch_backend)
        has_orch = bool(
            plug is not None
            and any(isinstance(e, dict) and e.get("provider") == "orchestration" for e in (plug.provides or ()))
        )
        if plug is None:
            warnings.append(f"orchestration provider {orch_backend!r} is configured in plugins.providers, but no plugin with that id was found")
        elif not plug.enabled:
            warnings.append(f"orchestration provider {orch_backend!r} is configured in plugins.providers, but plugin {orch_backend!r} is disabled")
        elif plug.reasons:
            warnings.append(f"orchestration provider {orch_backend!r} has plugin errors: {'; '.join(plug.reasons)}")
        elif not has_orch:
            warnings.append(f"plugin {orch_backend!r} is configured in plugins.providers.orchestration, but does not declare an 'orchestration' provider")
        warnings.append(
            f"orchestration backend {orch_backend!r} (from plugins.providers.orchestration or enabled orchestration plugin) is not applied by autopilot.tick() yet"
        )
    for prob in plugin_res.problems:
        if "orchestration" not in prob or prob in warnings:
            continue
        if orch_backend == "local" and prob.startswith("providers.orchestration: 'local' ") and "local" not in plugin_res.plugins:
            continue
        warnings.append(prob)
    active_self_applies = _read_active_self_applies(sr, now=now, reader=reader)
    live_self_apply_count = sum(1 for m in active_self_applies if m.get("alive") is not False)
    active_full_suites = _read_active_batched_full_suites(sr, now=now)
    budget = _compute_budget(
        cfg,
        bg_limit=sizing["background"]["effective"],
        bg_running=used["background"],
        self_apply_count=live_self_apply_count,
        full_suite_count=len(active_full_suites),
    )
    out = {
        "enabled": bool(cfg.get("enabled")),
        "orchestration": {"backend": orch_backend},
        "admission": _admission_payload(adm_enabled, decision, budget=budget),
        "budget": budget,
        "slots": {k: {"used": used[k], "limit": sizing[k]["effective"],
                      **({"mode": "auto", "bound": sizing[k]["bound"], "label": slot_sizing.label(sizing[k])}
                         if sizing[k]["mode"] == "auto" else {})} for k in used},
        "warnings": warnings,
        "runs": by_status,
        "active_maintenance": active_self_applies[0] if active_self_applies else None,
        "active_self_applies": active_self_applies,
        "hitl": {"open": len(open_items),
                 "notices": len(open_notices),
                 "ops_recovery": len(open_ops_recovery),
                 "first": [{"id": i["id"], "title": i["title"], "choices": i.get("choices") or []}
                           for i in open_items[:5]]},
        "last_tick": _read_last_tick(sr),
    }
    out["text"] = render_status(out)
    return out


def render_status(s: dict) -> str:
    orch = (s.get("orchestration") or {}).get("backend") or "local"
    adm_enabled = s["admission"].get("enabled", True)
    adm_line = (
        "admission: disabled (admit)"
        if not adm_enabled and s["admission"]["admit"]
        else "admission: " + ("admit" if s["admission"]["admit"] else "PAUSE")
    )
    if s["admission"].get("max_background_slots") is not None:
        adm_line += f" (background cap {s['admission']['max_background_slots']})"
    lines = [f"autopilot: {'enabled' if s['enabled'] else 'disabled'}",
             f"orchestration: {orch}",
             adm_line
             + "".join(f"\n  - {r}" for r in s["admission"]["reasons"])
             + (
                 "\n  top: " + ", ".join(
                     f"{p.get('name')}({p.get('cpu_pct')}%/{p.get('class')})"
                     for p in (s["admission"].get("top_processes") or [])[:5]
                 )
                 if s["admission"].get("top_processes")
                 else ""
             ),
             "slots: " + ", ".join(
                 f"{k} {v['used']}/{v['limit']}" + (f" ({v['label']})" if v.get("mode") == "auto" else "")
                 for k, v in s["slots"].items())]
    ams = s.get("active_self_applies")
    if not isinstance(ams, list):
        am = s.get("active_maintenance")
        ams = [am] if isinstance(am, dict) else []
    for am in ams:
        if not isinstance(am, dict):
            continue
        elapsed = am.get("elapsed_s")
        parts: list[str] = []
        if am.get("alive") is False:
            parts.append("awaiting reap")
        elif isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
            parts.append(f"running {elapsed}s")
        detail = f", {', '.join(parts)}" if parts else ""
        lines.append(
            f"maintenance: {am.get('kind') or 'self-apply'} {am.get('run_id') or '-'} "
            f"{am.get('branch') or '-'} (pid {am.get('pid') or '-'}{detail})"
        )
    for st, rs in s["runs"].items():
        lines.append(f"{st}: {len(rs)}")
        lines += [f"  {r['run_id']} {r['work_item_ref'] or '-'} {r['branch'] or '-'} {r['wait_reason'] or ''}".rstrip()
                  + (" accepted by loome on review, not run or merged" if r.get("accepted") else "")
                  + (f" merged to main, safety-relevant paths changed: {', '.join(r['safety_paths'])}"
                     if r.get("safety_paths") else "")
                  + (f" [{r['save']}]" if r.get("save") else "")
                  + (f"\n    {_outcome_line(r)}" if st == "manual" and r.get("outcome") else "") for r in rs]
    hitl_line = f"HITL open: {s['hitl']['open']}"
    extra_counts = []
    if s["hitl"].get("notices"):
        extra_counts.append(f"notices: {s['hitl']['notices']}")
    if s["hitl"].get("ops_recovery"):
        extra_counts.append(f"ops_recovery: {s['hitl']['ops_recovery']}")
    if extra_counts:
        hitl_line += f" ({', '.join(extra_counts)})"
    lines.append(hitl_line)
    lines += [f"  {i['id']} {i['title']} [{' / '.join(i['choices'])}]" for i in s["hitl"]["first"]]
    lt = s["last_tick"]
    lines.append(f"last tick: {lt['at'] if lt else 'never'}")
    lines += [f"warning: {w}" for w in s.get("warnings") or []]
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
    extra = {}
    root = Path(adapters_root) if adapters_root else Path(os.environ.get("LOOME_ADAPTERS_ROOT") or LOOME_ROOT / "adapters")
    try:  # the runner adapter names the absolute host binary the job's runs need
        for runner in discover_runners(root).values():
            extra.update(getattr(runner, "job_env", lambda: {})())
    except Exception:  # noqa: BLE001 - no runner adapter: the job still prints
        pass
    values["EXTRA_ENV"] = "".join(f"\n    <key>{escape(k)}</key><string>{escape(v)}</string>" for k, v in sorted(extra.items()))
    text = trigger_template(adapters_root).read_text(encoding="utf-8")
    for key, value in values.items():
        text = text.replace(f"@{key}@", value if key == "EXTRA_ENV" else escape(value))
    return text


def trigger_manager(adapters_root: Path | None = None):
    """The single installed platform trigger lifecycle manager (`adapters/*/trigger/manager.py`)."""
    root = Path(adapters_root) if adapters_root else Path(os.environ.get("LOOME_ADAPTERS_ROOT") or LOOME_ROOT / "adapters")
    root_res = root.resolve()
    found: list[tuple[str, Path]] = []
    if root.is_dir():
        for p in sorted(root.glob("*/trigger/manager.py")):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                resolved = p.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(root_res):
                continue
            found.append((p.parents[1].name, resolved))
    if len(found) != 1:
        names = ", ".join(str(path) for _name, path in found) or "(none installed)"
        raise AutopilotError(f"expected exactly one trigger manager, found: {names}")
    pkg_name, path = found[0]
    spec = importlib.util.spec_from_file_location(f"loome_trigger_mgr_{pkg_name}", path)
    if spec is None or spec.loader is None:
        raise AutopilotError(f"cannot load trigger manager: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def install_trigger(state_root: Path | str, *, workdir: Path | str | None = None,
                    adapters_root: Path | None = None, label: str | None = None,
                    load: bool = True) -> dict:
    """Render and install the platform trigger via the installed trigger manager adapter."""
    sr = Path(state_root).resolve()
    job_text = render_trigger(sr, workdir=workdir, adapters_root=adapters_root)
    mgr = trigger_manager(adapters_root)
    try:
        return mgr.install_trigger(job_text, home=Path.home(), state_root=sr, label=label, load=load)
    except ValueError as exc:
        raise AutopilotError(str(exc), "usage") from exc


def status_trigger(state_root: Path | str, *, adapters_root: Path | None = None) -> dict:
    """Inspect installed managed platform triggers via the installed trigger manager adapter."""
    sr = Path(state_root).resolve()
    mgr = trigger_manager(adapters_root)
    return mgr.status_triggers(home=Path.home(), state_root=sr, loome_root=LOOME_ROOT)


def uninstall_trigger(state_root: Path | str, *, adapters_root: Path | None = None,
                      label: str | None = None) -> dict:
    """Unload and remove managed platform triggers via the installed trigger manager adapter."""
    sr = Path(state_root).resolve()
    mgr = trigger_manager(adapters_root)
    try:
        return mgr.uninstall_triggers(home=Path.home(), state_root=sr, label=label)
    except ValueError as exc:
        raise AutopilotError(str(exc), "usage") from exc


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--self-apply-worker":
        sys.exit(_run_self_apply_worker(sys.argv[2]))
    if len(sys.argv) == 3 and sys.argv[1] == "--self-apply-exec":
        sys.exit(_run_self_apply_exec(sys.argv[2]))
    if len(sys.argv) == 3 and sys.argv[1] == "--batched-full-suite-worker":
        sys.exit(_run_batched_full_suite_worker(sys.argv[2]))
    sys.exit(2)
