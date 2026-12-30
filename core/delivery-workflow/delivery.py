#!/usr/bin/env python3
"""delivery: the agent CLI of the loome delivery workflow (README.md).

stdout carries one JSON envelope: {"schema": 1, "ok": true, "data": ..., "warnings": []}
or {"schema": 1, "ok": false, "error": {"code", "message"}}.
Exit codes: 0 ok, 1 error (including a blocked gate), 2 usage, 3 conflict (re-read and retry).
Python standard library only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import hashlib
import json
import os
import shlex
import sqlite3
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
if str(LOOME_ROOT) not in sys.path:
    sys.path.append(str(LOOME_ROOT))
sys.path.append(str(HERE.parent / "store"))

import autopilot as autopilot_mod  # noqa: E402
import branches as branches_mod  # noqa: E402
import branch_push  # noqa: E402
import branch_sync as branch_sync_mod  # noqa: E402
import callbacks as callbacks_mod  # noqa: E402
import checks as checks_mod  # noqa: E402
import config as cfg  # noqa: E402
import dashboard  # noqa: E402
import data as data_mod  # noqa: E402
import decision_check  # noqa: E402
import decision_promote  # noqa: E402
import delivery_audit as delivery_audit_mod  # noqa: E402
import digest_router as digest_router_mod  # noqa: E402
import evolve as evolve_mod  # noqa: E402
import feedback as feedback_mod  # noqa: E402
import gates  # noqa: E402
import inputs as inputs_mod  # noqa: E402
import release_checks as release_checks_mod  # noqa: E402
import work_items  # noqa: E402
import work_item_sync  # noqa: E402
import landscape  # noqa: E402
import leases  # noqa: E402
import media as media_mod  # noqa: E402
import observations as observations_mod  # noqa: E402
import personal_main  # noqa: E402
import pipeline as pipeline_mod  # noqa: E402
import ports  # noqa: E402
import pure  # noqa: E402
import quota_runs  # noqa: E402
import ready_reconcile as ready_reconcile_mod  # noqa: E402
import run_outcome  # noqa: E402
import self_apply as self_apply_mod  # noqa: E402
import acceptance  # noqa: E402
import assets as assets_mod  # noqa: E402
import signals as signals_mod  # noqa: E402
import stops as stops_mod  # noqa: E402
import telemetry as telemetry_mod  # noqa: E402
import telemetry_triage as telemetry_triage_mod  # noqa: E402
import testing  # noqa: E402
from core.workflow import external_wait as external_wait_mod  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402
import workbench_server  # noqa: E402
import worktree_bind as worktree_bind_mod  # noqa: E402
import worktree_gc as worktree_gc_mod  # noqa: E402
from core.handoff import drafts as handoff_drafts  # noqa: E402
from core.handoff import relay as callback_relay  # noqa: E402
from core.handoff import hitl as hitl_items  # noqa: E402
from core.handoff import routing as handoff_routing  # noqa: E402
from core.runner import model_tiers as model_tiers_mod  # noqa: E402
from core.workflow import autopilot_config, scheduling_history, slot_sizing, wake as wake_files  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path, request_digest, validate_request_id  # noqa: E402
from model import PROMOTED_WORK_ITEM_STATES, lead, parse_repo_ref  # noqa: E402

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_CONFLICT = 0, 1, 2, 3


def _default_env_rules_path() -> tuple[Path | None, bool]:
    """Resolve the Layer-1 `loome-env` intake-rules.json path and whether it is required."""
    override = os.environ.get("LOOME_ENV_RULES", "").strip()
    if override:
        return Path(override).expanduser(), True
    install_dir = str(LOOME_ROOT / "install")
    if install_dir not in sys.path:
        sys.path.insert(0, install_dir)
    from loome_install import extensions as install_ext  # noqa: PLC0415
    from loome_install.common import user_scope  # noqa: PLC0415
    try:
        scope_root = user_scope().root
        person = install_ext.environment(scope_root).get("person_dir")
    except (OSError, ValueError):
        return None, False
    if isinstance(person, str) and person.strip():
        cand = Path(person) / "intake-rules.json"
        try:
            if cand.is_file():
                return cand, False
        except (OSError, ValueError):
            pass
    try:
        landed = install_ext.person_dir(scope_root) / "intake-rules.json"
        if landed.is_file():
            return landed, False
    except (OSError, ValueError):
        return None, False
    return None, False


def _load_effective_rules(rules_path: Path | None) -> dict | None:
    """Load Layer-2 Space rules merged with optional Layer-1 `loome-env` guardrail rules."""
    env_path, env_required = _default_env_rules_path()
    env_rules = work_items.load_env_rules(env_path, required=env_required)
    return work_items.load_rules(rules_path, env_rules=env_rules) if (rules_path or env_rules) else None


class Parser(argparse.ArgumentParser):
    def error(self, message):
        emit({"schema": 1, "ok": False, "error": {"code": "usage", "message": message}})
        raise SystemExit(EXIT_USAGE)


def emit(obj) -> None:
    sys.stdout.write(json.dumps(lead(obj), ensure_ascii=False) + "\n")


def build_parser() -> argparse.ArgumentParser:
    p = Parser(prog="delivery", description=__doc__.splitlines()[0])
    p.add_argument("--config", help="project config (default: <repo>/.loome/config/project.json)")
    p.add_argument("--db", help="data store path, passed to `loome data --db`")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("config", help="show the resolved config and data CLI")

    ip = sub.add_parser("work-item", help="the unified work-item queue (Scheme B)")
    ip.add_argument("--rules", help="rules file (default: config paths.intake_rules)")
    ip.add_argument("--no-sync", action="store_true", help="skip automatic cross-machine records sync")
    isub = ip.add_subparsers(dest="icmd", required=True)

    def _wi_sub(name: str, **kwargs):
        sp = isub.add_parser(name, **kwargs)
        sp.add_argument("--no-sync", action="store_true", default=argparse.SUPPRESS,
                        help="skip automatic cross-machine records sync")
        return sp

    s = _wi_sub("add", help="record a work item (deduplicated by source+ref)")
    s.add_argument("--source", required=True, help=f"one of: {', '.join(work_items.sources())}")
    s.add_argument("--ref", required=True, help="stable id within the source")
    s.add_argument("--title", required=True)
    s.add_argument("--summary")
    s.add_argument("--requester")
    s.add_argument("--assignee")
    s.add_argument("--type", choices=work_items.TYPES, help="work_item type (epic, feature, bug, improvement, chore, task)")
    s.add_argument("--parent", metavar="REF", help="parent work_item reference")
    s.add_argument("--visibility", choices=work_items.VISIBILITIES, help="private (default for intake) or shared")
    s.add_argument("--status", choices=work_items.STATES, help="initial status (default: intake)")
    s.add_argument("--repo", action="append", help="logical repo or sub-project it touches (repeatable)")
    s.add_argument("--priority", choices=work_items.PRIORITIES, help="suggested priority")
    s.add_argument("--link", action="append")
    s.add_argument("--attachment", action="append", help="local image or video file path to attach (repeatable)")
    s.add_argument("--received-at", help="ISO time the request was made in its channel")
    s.add_argument("--due", help="ISO date/time the requester or platform expects it done")
    s.add_argument("--trigger", help="non-date condition that must hold before automatic pickup")
    s.add_argument("--derived-from", action="append", metavar="REF",
                   help="parent work_item or decision this came from (repeatable)")
    s.add_argument("--depends-on", action="append", metavar="REF",
                   help="work_item that must finish before this is ready (repeatable)")
    s.add_argument("--blocks-release", action="append", metavar="WORK_ITEM",
                   help="parent/epic work_item whose release this item hard-blocks until resolved (repeatable)")
    s.add_argument("--warns-release", action="append", metavar="WORK_ITEM",
                   help="parent/epic work_item where this item emits a soft release reminder until resolved (repeatable)")
    s.add_argument("--blocks-completion", action="append", metavar="WORK_ITEM",
                   help="parent/epic work_item whose completed phase this item blocks until closed (does not block released; repeatable)")
    s.add_argument("--unblock-delay", metavar="DURATION",
                   help="delay before revisit_at after depends_on upstreams resolve (e.g. 30m, 24h, 14d, 2w)")
    s.add_argument("--pre-release", action="append", metavar="WORK_ITEM",
                   help="parent/epic work_item this pre-release item applies to; mode chosen by --pre-release-mode (repeatable)")
    s.add_argument("--pre-release-mode", choices=work_items.PRE_RELEASE_MODES, default=None,
                   help="mode for --pre-release: auto (default, requires confirmation), hard (blocks_release), "
                        "or soft (warns_release)")
    s.add_argument("--subject-version", help="subject commit or loome fingerprint (used for regression detection)")
    s.add_argument("--bucket", choices=work_items.BUCKETS, help="queue bucket (default: telemetry for telemetry source, else work)")
    s.add_argument("--channel-origin", help="JSON (or @file) structured channel origin envelope (kept on private feedback sidecar)")
    s.add_argument("--callback", action="append", help="JSON (or @file) declarative post-lifecycle callback (repeatable)")
    s.add_argument("--input-id", help="Tier-1 input ledger id that originated this work item")
    s.add_argument("--by", default="agent", help="who recorded it")

    s = _wi_sub("list", help="open work items sorted by priority, due, received")
    s.add_argument("--status", action="append", choices=work_items.STATES)
    s.add_argument("--type", action="append", choices=work_items.TYPES)
    s.add_argument("--visibility", choices=work_items.VISIBILITIES)
    s.add_argument("--parent", metavar="REF", help="direct children of this work_item, or 'none' for top-level")
    s.add_argument("--bucket", choices=(*work_items.BUCKETS, "all"),
                   help="queue bucket (default: work unless --view or --source telemetry)")
    s.add_argument("--view", choices=work_items.VIEWS,
                   help="curated view: triage, ready, waiting, snoozed, future, telemetry, suggestions, archived, prep, decide")
    s.add_argument("--include-future", action="store_true",
                   help="include deferred, waiting, conditional (trigger/revisit_at/blocked_by) and pre-release gated items in the default list")
    s.add_argument("--source", action="append", help="only items from this source (repeatable)")
    s.add_argument("--assignee", action="append", help="only items assigned to this username (repeatable)")
    s.add_argument("--repo", action="append", help="only items touching this repo (repeatable)")
    s.add_argument("--ready", action="store_true",
                   help="only ready items with no unresolved depends_on, open trigger or missing bug repro")
    s.add_argument("--auto-start", action="store_true", help="only items with auto_start enabled")
    s.add_argument("--reason-code", choices=work_items.REASON_CODES,
                   help="only items closed with this structured reason, in any state")
    s.add_argument("--pre-release", metavar="WORK_ITEM",
                   help="only pre-release items (blocks_release or warns_release) linked to this work_item")

    s = _wi_sub("next", help="top ready auto-start work item for immediate or idle pickup, or null")
    s.add_argument("--assignee", action="append", help="only items assigned to this username (repeatable)")
    s.add_argument("--repo", action="append", help="only items touching this repo (repeatable)")

    s = _wi_sub("show")
    s.add_argument("id")

    s = _wi_sub("decide", help="human decision on a work item")
    s.add_argument("id")
    s.add_argument("--decision", required=True, choices=list(work_items.DECISIONS))
    s.add_argument("--by", required=True, help="username of the decider")
    s.add_argument("--priority", choices=work_items.PRIORITIES)
    s.add_argument("--reason")
    s.add_argument("--duplicate-of", help="the kept work item")
    s.add_argument("--auto-start", action="store_true", help="start or run automatically without asking again")
    s.add_argument("--due", help="set or change the expected completion time (ISO)")
    s.add_argument("--revisit-at", help="with defer or needs_info: when to look again (ISO)")
    s.add_argument("--trigger", help="with defer: non-date condition before automatic pickup")
    s.add_argument("--clear-trigger", action="store_true", help="with accept: clear an existing trigger condition")
    s.add_argument("--waiting-on", help="with needs_info: who has to answer")
    s.add_argument("--repro", help="with accept: the reproduction (path to a script or test, plus environment)")
    s.add_argument("--queue-repro", action="store_true",
                   help="with accept on an un-reproduced bug: confirm and queue for automatic reproduction before auto-accept")
    s.add_argument("--fixed-in", help="subject version (commit or loome fingerprint) that closed this item")

    s = _wi_sub("edit", help="change title, type, parent, repos, branch, due, assignee, trigger or add a note; --review reopens")
    s.add_argument("id")
    s.add_argument("--by", required=True)
    s.add_argument("--title")
    s.add_argument("--type", choices=work_items.TYPES)
    s.add_argument("--parent", metavar="REF", help="set parent work_item, or 'none' to clear")
    s.add_argument("--repo", action="append", help="given at least once: replaces the repo list")
    s.add_argument("--branch", help="target git branch name")
    s.add_argument("--due", help="ISO date/time")
    s.add_argument("--assignee", help="username of who should handle it")
    s.add_argument("--trigger", help="set or replace the non-date trigger condition")
    s.add_argument("--clear-trigger", action="store_true", help="clear an existing trigger condition")
    s.add_argument("--unblock-delay", metavar="DURATION",
                   help="set or replace unblock delay duration (e.g. 30m, 24h, 14d, 2w)")
    s.add_argument("--clear-unblock-delay", action="store_true", help="clear an existing unblock_delay")
    s.add_argument("--note", help="appended to the summary with a time and source stamp")
    s.add_argument("--link", action="append", help="add URL link(s) to the work item (repeatable)")
    s.add_argument("--attachment", action="append", help="attach local image or video file path (repeatable)")
    s.add_argument("--fixed-in", help="subject version (commit or loome fingerprint) that closed this item")
    s.add_argument("--source-ref", help="where the edit came from, e.g. run:<id>")
    s.add_argument("--review", action="store_true",
                   help="a ready, deferred or needs_info item goes back to intake for a second decision; with --note, "
                        "so does a bug declined as cannot_reproduce, and it gets one more repro attempt")

    s = _wi_sub("repro", help="record a bug reproduction; matching rules then accept it")
    s.add_argument("id")
    s.add_argument("--evidence", required=True, help="repro script or failing test, and the environment")
    s.add_argument("--by", required=True)

    s = _wi_sub("start", help="start a ready work item (promotes to shared + in_progress)")
    s.add_argument("id")
    s.add_argument("--by", required=True)
    s.add_argument("--key", help="legacy requirement id (optional)")
    s.add_argument("--parent", help="optional parent/epic work_item ref")
    s.add_argument("--title", help="updated title (default: keep existing title)")
    s.add_argument("--status", default="in_progress", choices=("in_progress", "verifying", "ready"),
                   help="target status (default: in_progress)")
    s.add_argument("--external-ref", action="append", help="platform reference, e.g. <provider>:<ws>:story:<id>")

    s = _wi_sub("complete", help="complete a ready/in_progress/verifying work item directly as done")
    s.add_argument("id")
    s.add_argument("--by", required=True)
    s.add_argument("--result", required=True, help="what was done, with commit or evidence")

    s = _wi_sub("link", help="link a work item to a parent, prerequisite, pre-release gate, or related record")
    s.add_argument("id")
    s.add_argument("rel", choices=work_items.LINK_RELS)
    s.add_argument("target", help="target work_item or decision reference")
    s.add_argument("--unblock-delay", metavar="DURATION",
                   help="with depends_on: delay before revisit_at after upstreams resolve (e.g. 14d, 24h)")

    s = _wi_sub("unlink", help="remove a relationship from a work item")
    s.add_argument("id")
    s.add_argument("rel", choices=work_items.LINK_RELS)
    s.add_argument("target", help="target record reference")

    s = _wi_sub("attach-report", help="attach an N:1 user report to a work item's private feedback sidecar")
    s.add_argument("id")
    s.add_argument("--source", required=True, help=f"one of: {', '.join(work_items.sources())}")
    s.add_argument("--ref", required=True, help="stable report id within the source")
    s.add_argument("--input-id", help="optional Tier-1 input ledger id")
    s.add_argument("--requester")
    s.add_argument("--display-name")
    s.add_argument("--channel-origin", help="JSON (or @file) structured channel origin envelope")
    s.add_argument("--received-at", help="ISO time the report was made")
    s.add_argument("--note")
    s.add_argument("--link", action="append", help="add URL link(s) to the work item (repeatable)")
    s.add_argument("--attachment", action="append", help="attach local image or video file path (repeatable)")
    s.add_argument("--by", default="agent")

    s = _wi_sub("archive", help="archive an open work item (reversible on recurrence)")
    s.add_argument("id")
    s.add_argument("--by", required=True)
    s.add_argument("--reason", required=True)

    s = _wi_sub("spawn", help="spawn a sanitized cross-Space work item (raw context stays on private FB- sidecar)")
    s.add_argument("id", help="source work_item ref")
    s.add_argument("--to-space", required=True, help="target Space slug (e.g. loome, personal)")
    s.add_argument("--title", help="sanitized title for the target Space work item")
    s.add_argument("--summary", default="", help="sanitized summary (never copies raw source summary)")
    s.add_argument("--type", choices=work_items.TYPES, help="work_item type (default: source type)")
    s.add_argument("--lane", help="optional lane profile for the spawned item")
    s.add_argument("--priority", choices=work_items.PRIORITIES)
    s.add_argument("--repo", action="append", help="repo in target Space (repeatable)")
    s.add_argument("--no-depends-on", action="store_true", help="do not attach depends_on from source to spawned item")
    s.add_argument("--by", default="agent")

    s = _wi_sub("archive-stale", help="archive idle telemetry or suggestion items (work requires --include-work --confirm)")
    s.add_argument("--bucket", choices=(*work_items.BUCKETS, "all"), default="telemetry")
    s.add_argument("--days", type=int, default=30)
    s.add_argument("--by", default="reconcile")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--include-work", action="store_true")
    s.add_argument("--confirm", action="store_true")

    s = _wi_sub("reconcile-merged", help="scan aged open intake/ready items for strong target-branch commit matches")
    s.add_argument("--dry-run", action="store_true", help="report candidate matches without mutating records")
    s.add_argument("--min-age-hours", type=float, default=24.0, help="only inspect items older than N hours (default: 24)")
    s.add_argument("--commit-window", type=int, default=1000, help="bounded git log commits per repo (default: 1000)")

    s = _wi_sub("triage-telemetry", help="auto-archive noise, cluster similar telemetry items, and promote loome clusters at low priority")
    s.add_argument("--stale-days", type=int, help="archive idle telemetry older than N days (default: config or 30)")
    s.add_argument("--priority", choices=work_items.PRIORITIES, help="promotion priority (default: config or P3)")
    s.add_argument("--by", default="autopilot:telemetry")
    s.add_argument("--dry-run", action="store_true")

    s = _wi_sub("callback-add", help="attach or replace a declarative callback on a work item's private feedback sidecar")
    s.add_argument("id")
    s.add_argument("--callback", required=True, help="JSON (or @file) callback specification")
    s.add_argument("--by", default="agent")

    s = _wi_sub("prep-record", help="store the processor's result in the private feedback sidecar `prep`")
    s.add_argument("id")
    s.add_argument("--data", required=True, help="prep JSON: @<file>, or - for stdin")
    s.add_argument("--by", required=True, help="who or what produced it")

    s = _wi_sub("push", help="put every item waiting for a decision to the owner as a HITL item, with one overview")
    s.add_argument("--by", required=True, help="who or what runs the push")
    s.add_argument("--dry-run", action="store_true", help="show what would be opened, kept or superseded; write nothing")

    s = _wi_sub("prep-apply", help="carry out an item's prep suggestion, with optional overrides")
    s.add_argument("id")
    s.add_argument("--by", required=True, help="username of the decider")
    s.add_argument("--decision", choices=list(work_items.DECISIONS), help="overrides the suggested decision")
    s.add_argument("--priority", choices=work_items.PRIORITIES, help="overrides the suggested priority")
    s.add_argument("--reason", help="overrides the suggested reason")

    _wi_sub("apply-rules", help="re-run rules over items still in intake")

    s = _wi_sub("collect", help="collect open items from registered adapter intake collectors")
    s.add_argument("--source", action="append", help="only collect from this source (repeatable)")
    s.add_argument("--dry-run", action="store_true", help="fetch and preview candidates without writing records")

    mp = isub.add_parser("media", help="inspect or materialize attached images and videos")
    mp.add_argument("--no-sync", action="store_true", default=argparse.SUPPRESS,
                    help="skip automatic cross-machine records sync")
    msub = mp.add_subparsers(dest="mcmd", required=True)
    for mcmd, mhelp in (
        ("list", "list stored attachments (with exists_locally) and links for a work item"),
        ("fetch", "materialize local and remote attachments into <state-root>/attachments/<ref>/"),
    ):
        ms = msub.add_parser(mcmd, help=mhelp)
        ms.add_argument("id")
        ms.add_argument("--no-sync", action="store_true", default=argparse.SUPPRESS,
                        help="skip automatic cross-machine records sync")
    ms_attach = msub.add_parser("attach", help="attach local image/video files to a work item (input or verification)")
    ms_attach.add_argument("id")
    ms_attach.add_argument("--file", dest="files", action="append", required=True,
                           help="local image or video file path to attach (repeatable)")
    ms_attach.add_argument("--role", choices=("input", "verification"), default="input",
                           help="attachment role: input (bug/req) or verification (post-fix callback screenshot)")
    ms_attach.add_argument("--alt", help="short alt text / caption for verification screenshot")
    ms_attach.add_argument("--origin", default="local", help="origin label (default: local)")
    ms_attach.add_argument("--no-sync", action="store_true", default=argparse.SUPPRESS,
                           help="skip automatic cross-machine records sync")

    inpp = sub.add_parser("inputs", help="Tier-1 private input ledger: add, q, promote, prune")
    inpsub = inpp.add_subparsers(dest="inpcmd", required=True)
    s = inpsub.add_parser("add", help="record an inbound user input to <state-root>/inputs/<yyyy-mm>.jsonl")
    s.add_argument("--adapter", default="manual", help="channel adapter name (e.g. manual, bot, im)")
    s.add_argument("--source", default="manual", help="intake source category")
    s.add_argument("--ref", default="", help="stable source reference")
    s.add_argument("--summary", required=True, help="short redacted summary of user input")
    s.add_argument("--actor", help="actor username or slug")
    s.add_argument("--display-name", help="actor display name")
    s.add_argument("--channel-origin", help="JSON (or @file) structured channel origin envelope")
    s.add_argument("--repo", action="append", help="logical repo (repeatable)")
    s.add_argument("--received-at", help="ISO timestamp")
    s.add_argument("--disposition", default="pending")
    s.add_argument("--input-id", help="explicit inp-... id")
    s.add_argument("--retention-days", type=int, default=inputs_mod.RETENTION_DAYS)

    s = inpsub.add_parser("q", help="query Tier-1 private input ledger")
    s.add_argument("--adapter")
    s.add_argument("--actor")
    s.add_argument("--conversation-id")
    s.add_argument("--disposition")
    s.add_argument("--text")
    s.add_argument("--since-days", type=int)
    s.add_argument("--limit", type=int, default=50)

    s = inpsub.add_parser("promote", help="promote a Tier-1 input into a new private work_item + feedback sidecar or attach to an existing work_item")
    s.add_argument("input_id")
    s.add_argument("--to", dest="target_work_item", help="existing work_item ref to attach as N:1 report")
    s.add_argument("--title", help="title for new work_item (default: input summary)")
    s.add_argument("--type", choices=work_items.TYPES)
    s.add_argument("--repo", action="append")
    s.add_argument("--by", default="agent")

    s = inpsub.add_parser("prune", help="delete Tier-1 inputs older than N days (default 90)")
    s.add_argument("--days", type=int, default=inputs_mod.RETENTION_DAYS)

    hp = sub.add_parser("handoff", help="human-gated outbound handoff drafts (G1-G4)")
    hsub = hp.add_subparsers(dest="hcmd", required=True)
    s = hsub.add_parser("draft", help="create a pending outbound handoff draft")
    s.add_argument("--adapter", required=True)
    s.add_argument("--target-kind", required=True, choices=handoff_drafts.TARGET_KINDS)
    s.add_argument("--target", required=True)
    s.add_argument("--body", required=True)
    s.add_argument("--title", default="")
    s.add_argument("--trust-zone", choices=handoff_routing.TRUST_ZONES, default="internal_im")
    s.add_argument("--mention", action="append")
    s.add_argument("--work-item-id")
    s.add_argument("--callback-id")
    s.add_argument("--event-name")
    s.add_argument("--hitl-type", choices=handoff_routing.HITL_TYPES)
    s.add_argument("--channel-origin", help="JSON (or @file) structured channel origin envelope")
    s.add_argument("--idempotency-key")
    s.add_argument("--by", default="agent")

    s = hsub.add_parser("list", help="list handoff drafts")
    s.add_argument("--status", choices=handoff_drafts.DRAFT_STATUSES)
    s.add_argument("--work-item-id")

    s = hsub.add_parser("show", help="show a handoff draft")
    s.add_argument("draft_id")

    s = hsub.add_parser("edit", help="edit a pending handoff draft (updates payload_sha256)")
    s.add_argument("draft_id")
    s.add_argument("--body")
    s.add_argument("--title")
    s.add_argument("--mention", action="append")
    s.add_argument("--by", default="user")

    s = hsub.add_parser("reject", help="reject a handoff draft and enter suppression cooldown")
    s.add_argument("draft_id")
    s.add_argument("--reason", required=True)
    s.add_argument("--cooldown-days", type=int, default=handoff_drafts.DEFAULT_REJECTION_COOLDOWN_DAYS)
    s.add_argument("--by", default="user")

    s = hsub.add_parser("defer", help="defer a handoff draft until a later time")
    s.add_argument("draft_id")
    s.add_argument("--revisit-at", required=True)
    s.add_argument("--reason")
    s.add_argument("--by", default="user")

    s = hsub.add_parser("send", help="send a reviewed handoff draft (requires --confirm and exact --sha256)")
    s.add_argument("draft_id")
    s.add_argument("--confirm", action="store_true")
    s.add_argument("--sha256")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--relay", action="store_true",
                   help="enqueue confirmed draft into cross-environment callback relay queue instead of local send")
    s.add_argument("--by", default="user")

    hitlp = sub.add_parser("hitl", help="HITL escalation routing (who to contact and where)")
    hitlsub = hitlp.add_subparsers(dest="hitlcmd", required=True)
    s = hitlsub.add_parser("route", help="resolve HITL route for a given escalation type")
    s.add_argument("--type", dest="hitl_type", required=True, choices=handoff_routing.HITL_TYPES)
    s.add_argument("--work-item", help="optional work_item ref to pull channel_origin, repos and priority")
    s.add_argument("--repo")
    s.add_argument("--priority", choices=work_items.PRIORITIES)
    s.add_argument("--interactive", action="store_true", help="whether an interactive session is active")

    s = hitlsub.add_parser("list", help="list the open HITL items; read-only (use `hitl flush` to send queued ones)")
    s.add_argument("--all", action="store_true", help="include closed items")
    s.add_argument("--include-notices", action="store_true", help="include informational notices in items")
    s.add_argument("--grouped", action="store_true",
                   help="collapse superseded duplicate H4 items in `items` alongside `h4_groups`")
    s.add_argument("--json", action="store_true", help="accepted for symmetry; output is always the JSON envelope")
    hitlsub.add_parser("flush", help="send queued HITL items to the configured outlets")
    s = hitlsub.add_parser("show", help="show one HITL item")
    s.add_argument("item_id")
    s = hitlsub.add_parser("answer", help="answer a HITL item by id; dispatches to its origin")
    s.add_argument("item_id", help="HITL item id, or with --group a root/child work item ref or H4 item id")
    s.add_argument("choice", help="one of the item's choices, or free text when it has none")
    s.add_argument("--group", action="store_true",
                   help="answer all active H4 items under the matching root work item (and close superseded duplicates on accept/rework)")
    s.add_argument("--text", help="extra text delivered with the answer")
    s.add_argument("--answer", action="append", metavar="QUESTION=ANSWER",
                   help="a stopped run's question, with the choice `answer and continue`: the answer to one of "
                        "the item's `outcome.needs` (e.g. q1=<option or text>; repeatable)")
    s.add_argument("--priority", choices=work_items.PRIORITIES, help="work item: the priority of an accept")
    s.add_argument("--reason", help="work item: the reason (default: --text, else the suggestion's)")
    s.add_argument("--rules", help="work item: rules file (default: config paths.intake_rules)")
    s.add_argument("--by", required=True, help="who answers")
    s.add_argument("--confirm", action="store_true", help="G3 confirmation for a reply into a non-owner thread")
    s.add_argument("--no-auto-rework", action="store_true",
                   help="for H4 rework: record the rework answer only without queueing automatic rework")
    s = hitlsub.add_parser(
        "batch-recommend",
        help="preview or apply safe recommended answers to open HITL items (dry-run by default)",
        epilog="Exit codes: 0 ok (including dry-run and safely skipped items), 1 error, 2 usage, 3 partial success or CAS conflict.",
    )
    s.add_argument("--scope", help="filter open HITL items by scope (e.g. loome, loome-workspace, or project/epic ref)")
    br_mode = s.add_mutually_exclusive_group()
    br_mode.add_argument("--dry-run", action="store_true",
                         help="preview eligible and skipped items without mutating anything (default)")
    br_mode.add_argument("--apply", action="store_true",
                         help="submit eligible recommended answers with per-item CAS and audit logging (requires --by)")
    s.add_argument("--by", help="who approves the batch apply (required with --apply)")
    s.add_argument("--limit", type=int, help="maximum number of eligible items to include")
    s.add_argument("--json", action="store_true", help="accepted for symmetry; output is always the JSON envelope")
    s = hitlsub.add_parser("sweep", help="sweep stale HITL notices and obsolete run items")
    s.add_argument("--older-than-days", type=float, default=7,
                   help="only sweep items at least N days old (default: 7; 0 includes today's)")
    s.add_argument("--notices", action="store_true",
                   help="include zero-choice notices and noted-only empty-origin notices (default when no category flag is given)")
    s.add_argument("--stale-runs", action="store_true",
                   help="include stale manual run H6 items without structured questions or for finished runs")
    s.add_argument("--apply", action="store_true", help="actually close candidates (default is dry-run)")
    s.add_argument("--by", help="who performs the sweep (required with --apply)")

    cbp = sub.add_parser("callbacks", help="declarative callback outbox, relay queue, and manual emission")
    cbsub = cbp.add_subparsers(dest="cbcmd", required=True)
    for outbox_cmd in ("list", "outbox"):
        s = cbsub.add_parser(outbox_cmd, help="list callback outbox records")
        s.add_argument("--work-item-id")
        s.add_argument("--status")
        s.add_argument("--event", choices=callbacks_mod.EVENTS)
    s = cbsub.add_parser("emit", help="emit a lifecycle callback event manually")
    s.add_argument("--event", required=True, choices=callbacks_mod.EVENTS)
    s.add_argument("--work-item", help="work_item ref")
    s.add_argument("--parent", help="optional parent/epic work_item ref")
    s.add_argument("--context", help="JSON (or @file) event context")
    s.add_argument("--draft", action="store_true", help="force draft-only mode (do not auto-deliver even for mode='auto' callbacks)")
    s = cbsub.add_parser("backfill", help="inventory, draft, or auto-deliver completion callbacks for previously completed external items")
    s.add_argument("--source", action="append", help="filter by source (repeatable)")
    s.add_argument("--limit", type=int, help="maximum number of missing items to process")
    s.add_argument("--draft", action="store_true", help="draft-only: create reviewable handoff drafts and never auto-send (overrides --apply/--auto-deliver)")
    s.add_argument("--apply", action="store_true", help="respect each callback mode: auto-deliver mode='auto' after G1/G2 (when live transport is configured) and draft mode='draft'")
    s.add_argument("--auto-deliver", action="store_true", help="explicitly enable mode='auto' delivery (implies --apply unless --draft is also set)")

    cbrelay = cbsub.add_parser("relay", help="cross-environment callback relay queue (list, show, ack, enqueue)")
    cbrelaysub = cbrelay.add_subparsers(dest="cbrelaycmd", required=True)
    s = cbrelaysub.add_parser("list", help="list relay queue items (default status: pending)")
    s.add_argument("--adapter", help="filter by adapter name")
    s.add_argument("--status", choices=(*callback_relay.RELAY_STATUSES, "all"), default="pending",
                   help="filter by status (default: pending)")
    s.add_argument("--work-item-id", help="filter by work_item id")
    s.add_argument("--limit", type=int, help="maximum number of items to return")
    s = cbrelaysub.add_parser("show", help="show a single relay queue item")
    s.add_argument("relay_id")
    s = cbrelaysub.add_parser("ack", help="acknowledge delivery of a relay item and record G4 receipt on sent")
    s.add_argument("relay_id")
    s.add_argument("--status", required=True, choices=callback_relay.RELAY_ACK_STATUSES)
    s.add_argument("--by", required=True, help="consumer identity recording the receipt")
    s.add_argument("--external-ref", help="optional external message/comment reference id")
    s.add_argument("--error", help="optional error detail when --status failed")
    s = cbrelaysub.add_parser("enqueue", help="enqueue a G1-checked, G2-checked outbound item into the relay queue")
    s.add_argument("--adapter", required=True)
    s.add_argument("--target-kind", required=True, choices=handoff_drafts.TARGET_KINDS)
    s.add_argument("--target", required=True)
    s.add_argument("--body", required=True)
    s.add_argument("--title", default="")
    s.add_argument("--mention", action="append")
    s.add_argument("--trust-zone", choices=handoff_routing.TRUST_ZONES, default="internal_im")
    s.add_argument("--work-item-id")
    s.add_argument("--parent-id")
    s.add_argument("--event-name", choices=callbacks_mod.EVENTS)
    s.add_argument("--mode", choices=callback_relay.RELAY_MODES, default="auto",
                   help="delivery policy mode ('auto' only; for draft mode use `handoff send <draft-id> --confirm --sha256 <sha> --relay`)")
    s.add_argument("--idempotency-key")
    s.add_argument("--channel-origin", help="JSON (or @file) structured channel origin envelope")

    arp = sub.add_parser("archive", help="completed delivery archive")
    arsub = arp.add_subparsers(dest="arcmd", required=True)
    s = arsub.add_parser("list", help="list completed delivery archive entries (newest first)")
    s.add_argument("--limit", type=int, default=50)
    s.add_argument("--source", help="filter by source")
    s.add_argument("--work-item-id", help="filter by work_item id")

    wp = sub.add_parser("wait", help="external wait nodes (register, list, show, ingest, resolve, cancel, timers, poll)")
    wsub = wp.add_subparsers(dest="wcmd", required=True)
    s = wsub.add_parser("register", help="register an ExternalWait and optionally suspend owning run")
    s.add_argument("--owner-kind", required=True, choices=("run", "work_item", "session"))
    s.add_argument("--owner-id", required=True)
    s.add_argument("--channel", required=True)
    s.add_argument("--target", default="")
    s.add_argument("--run-id")
    s.add_argument("--work-item")
    s.add_argument("--group-id")
    s.add_argument("--fan-in", dest="fan_in", choices=("any", "all"), default="all")
    s.add_argument("--token")
    s.add_argument("--match-spec", help="JSON object for structural matching and optional Stage B rubric")
    s.add_argument("--trust-zone", default="internal")
    s.add_argument("--nudge-after", type=int, help="seconds until owner-only reminder notice")
    s.add_argument("--deadline-after", type=int, help="seconds until deadline action (default: hitl)")
    s.add_argument("--deadline-action", choices=("hitl", "cancel", "expire"), default="hitl")
    s.add_argument("--no-suspend", action="store_true", help="do not suspend owning run row")
    s = wsub.add_parser("list", help="list external waits")
    s.add_argument("--status", choices=("pending", "resolved", "expired", "cancelled", "escalated"))
    s.add_argument("--channel")
    s.add_argument("--owner-kind", choices=("run", "work_item", "session"))
    s.add_argument("--owner-id")
    s.add_argument("--group-id")
    s.add_argument("--limit", type=int, default=100)
    s = wsub.add_parser("show", help="show one external wait and its matched events")
    s.add_argument("wait_id")
    s = wsub.add_parser("cancel", help="cancel a pending external wait")
    s.add_argument("wait_id")
    s.add_argument("--reason", default="cancelled")
    s = wsub.add_parser("resolve", help="manually resolve a pending external wait")
    s.add_argument("wait_id")
    s.add_argument("--summary", default="")
    s.add_argument("--actor", default="owner")
    s = wsub.add_parser("ingest", help="ingest an external inbound event (always trust=external, G1 redacted)")
    s.add_argument("--channel", required=True)
    s.add_argument("--source-ref", default="")
    s.add_argument("--actor")
    s.add_argument("--event-type", default="message")
    s.add_argument("--payload", default="")
    s.add_argument("--token")
    s.add_argument("--wait-id")
    s.add_argument("--idempotency-key")
    s = wsub.add_parser("poll", help="poll enabled wait_poller plugins")
    s.add_argument("--channel")
    wsub.add_parser("timers", help="check nudge_at and deadline_at timers on pending external waits")

    gp = sub.add_parser("gate", help="stage gates (docs/stages.md)")
    gsub = gp.add_subparsers(dest="gcmd", required=True)
    s = gsub.add_parser("check", help="check a phase's gates; writes nothing")
    s.add_argument("--evidence", required=True)
    s.add_argument("--phase", help="phase to enter (default: the file's phase)")
    s.add_argument("--work-item", help="work_item reference for pre-release gate checks (default: evidence requirement_id)")
    s.add_argument("--checks", help="optional path to release-checks.json (default: sibling next to --evidence)")
    s.add_argument("--root", action="append", help="checkout of the repository the tests ran in, to compare "
                                  "the test run with (default: the current directory); `<repo>=<checkout>` per "
                                  "repo, repeatable")
    s = gsub.add_parser("advance", help="check, then record the phase and status on the work item")
    s.add_argument("work_item")
    s.add_argument("--phase", required=True, choices=gates.PHASES)
    s.add_argument("--evidence", help="gate-evidence.json (not needed for rework)")
    s.add_argument("--checks", help="optional path to release-checks.json (default: sibling next to --evidence)")
    s.add_argument("--by", required=True)
    s.add_argument("--rework-reason")
    s.add_argument("--root", action="append", help="checkout of the repository the tests ran in, to compare "
                                  "the test run with (default: the current directory); `<repo>=<checkout>` per "
                                  "repo, repeatable")
    s = gsub.add_parser("pre-release", help="list hard and soft pre-release work items for a target work item; writes nothing")
    s.add_argument("work_item", help="work_item reference (number, alias or ID)")
    gcp = gsub.add_parser("checks", help="declarative release-checks.json: add, list, record, escalate")
    gcsub = gcp.add_subparsers(dest="gccmd", required=True)
    s = gcsub.add_parser("add", help="add or update a check in release-checks.json")
    s.add_argument("--evidence", help="gate-evidence.json (used to locate sibling release-checks.json)")
    s.add_argument("--checks", help="explicit path to release-checks.json")
    s.add_argument("--id", required=True, dest="check_id", help="unique check id (e.g. RC-1)")
    s.add_argument("--when", required=True, choices=release_checks_mod.VALID_WHEN)
    s.add_argument("--mode", required=True, choices=release_checks_mod.VALID_MODE)
    s.add_argument("--verify", required=True, help="read-only command, query, or verification instruction")
    s.add_argument("--fallback", default="", help="rollback or escalation guidance on failure")
    s.add_argument("--title", help="optional short label")
    s.add_argument("--requirement-id", help="optional requirement id stored in the manifest")
    s = gcsub.add_parser("list", help="list declared checks and their status from gate-evidence.json")
    s.add_argument("--evidence", help="gate-evidence.json (also locates sibling release-checks.json)")
    s.add_argument("--checks", help="explicit path to release-checks.json")
    s = gcsub.add_parser("record", help="record a passed or failed check outcome in gate-evidence.json")
    s.add_argument("--evidence", required=True, help="gate-evidence.json")
    s.add_argument("--checks", help="explicit path to release-checks.json")
    s.add_argument("--id", required=True, dest="check_id")
    s.add_argument("--status", required=True, choices=("passed", "failed"))
    s.add_argument("--proof", required=True, help="verification output or proof summary")
    s.add_argument("--by", default="agent")
    s = gcsub.add_parser("escalate", help="escalate a check to an independent work_item and mark status escalated")
    s.add_argument("--evidence", required=True, help="gate-evidence.json")
    s.add_argument("--checks", help="explicit path to release-checks.json")
    s.add_argument("--id", required=True, dest="check_id")
    s.add_argument("--work-item", required=True, help="target work_item reference")
    s.add_argument("--reason", required=True, help="why the check is escalated")
    s.add_argument("--title", help="optional title for the created follow-up work_item")
    s.add_argument("--priority", choices=work_items.PRIORITIES)
    s.add_argument("--by", default="agent")

    s = sub.add_parser("tasks", help="the child work items of a parent work item")
    s.add_argument("work_item")
    s = sub.add_parser("decisions", help="review: check decisions binding a work item (`decisions <work_item>`), "
                                         "or promote decided prototype/dev decisions (`decisions promote --work-item <id>`)")
    s.add_argument("work_item")
    s.add_argument("--path", action="append", metavar="REPO:PATH",
                   help="a changed path; decisions whose scopes cover it are included (repeatable)")
    sub.add_parser("data", help="run `loome data`: delivery.py data <command> …")

    lease_dir_help = "lease directory (default: $LEASE_DIR, else <state-root>/runtime/leases)"
    pp = sub.add_parser("ports", help="dev server ports: declared per service, checked before start (docs/ports.md)")
    psub = pp.add_subparsers(dest="pcmd", required=True)
    psub.add_parser("list", help="validate delivery.ports and show each service's ports and which are in use")
    for name, text in (("preflight", "the port a new instance may use; refuses when it must not start"),
                       ("run", "preflight, then start the service's command with the port filled in")):
        s = psub.add_parser(name, help=text)
        s.add_argument("service")
        s.add_argument("--holder", default=os.environ.get("LEASE_HOLDER"),
                       help="who you are for a singleton's lease (default: $LEASE_HOLDER)")
        s.add_argument("--lease-dir", help=lease_dir_help)

    lp = sub.add_parser("lease", help="advisory leases on scarce shared resources (docs/ports.md)")
    lsub = lp.add_subparsers(dest="lcmd", required=True)

    def lease_cmd(name, text, resource=True, holder=True):
        c = lsub.add_parser(name, help=text)
        c.add_argument("--lease-dir", help=lease_dir_help)
        if resource:
            c.add_argument("resource")
        if holder:
            c.add_argument("--holder", required=True)
        return c

    def lease_opts(c, default_priority="normal"):
        c.add_argument("--task", required=True)
        c.add_argument("--priority", choices=leases.PRIORITIES, default=default_priority)
        c.add_argument("--reason", default="")
        c.add_argument("--ttl", type=int, default=30, help="minutes until it expires unless renewed")
        c.add_argument("--max-hold", type=int, default=60, help="minutes before renewing is refused while others wait")
        c.add_argument("--restore", default="", help="what to run to restore the resource on release")

    lease_opts(lease_cmd("acquire", "take the lease, or queue for it"))
    lease_cmd("renew", "renew a lease you hold")
    lease_cmd("release", "release a lease you hold").add_argument("--force", action="store_true")
    lease_cmd("release-all", "release every lease you hold and leave every queue", resource=False)
    s = lease_cmd("preempt", "take a lease from its holder (urgent, user-confirmed, after a grace period)")
    lease_opts(s, default_priority="urgent")
    s.add_argument("--grace-min", type=int, default=5)
    s.add_argument("--confirmed-by-user", action="store_true")
    lease_cmd("check", "fail with busy when someone else holds a live lease", holder=False).add_argument(
        "--holder", default="")
    s = lease_cmd("migrate", "copy live leases and queue entries once from an old lease directory",
                  resource=False, holder=False)
    s.add_argument("--from", dest="from_dir", required=True, help="the old store directory")
    s.add_argument("--confirmed-by-user", action="store_true",
                   help="proceed although the old store still holds live leases")
    s = lsub.add_parser("status", help="leases and queues")
    s.add_argument("resource", nargs="?")
    s.add_argument("--lease-dir", help=lease_dir_help)

    qp = sub.add_parser("quota", help="subscription quota snapshot and pool selection (docs/design/quota-balancing.md)")
    qsub = qp.add_subparsers(dest="qcmd", required=True)
    qsub.add_parser("refresh", help="read every quota reader and write the snapshot")
    s = qsub.add_parser("status", help="per-pool buckets, reserve, pace surplus and stale flag; writes nothing")
    s.add_argument("--refresh", action="store_true", help="refresh the snapshot first")
    s = qsub.add_parser("pick", help="which pool a task would start on; writes nothing")
    s.add_argument("--task-type", help="task type (see delivery.scheduling.task_types)")
    s.add_argument("--kind", help="intake kind, mapped by kind_task_type")
    s.add_argument("--impl-host", help="host of the implementer, for cross-host review")

    rp = sub.add_parser("run", help="scheduled runs on a quota pool, with auto-continue")
    rsub = rp.add_subparsers(dest="rcmd", required=True)
    for rcmd, rhelp in (
        ("start", "pick a pool, start a headless run, record it; a quota stop becomes waiting"),
        ("create", "enqueue a run (or DAG node) in queued status without launching immediately"),
    ):
        s = rsub.add_parser(rcmd, help=rhelp)
        s.add_argument("--task-type", help="task type (see delivery.scheduling.task_types)")
        s.add_argument("--kind", help="intake kind, mapped by kind_task_type")
        s.add_argument("--cwd", required=True, help="working directory (the run's worktree)")
        s.add_argument("--prompt-file", required=True, help="file holding the prompt")
        s.add_argument("--scheduled", action="store_true",
                       help="run a standalone timer chore in its own bounded slot, outside development")
        s.add_argument("--work-item", help="work_item reference the run belongs to")
        s.add_argument("--adhoc", action="store_true",
                       help="explicitly mark a maintenance run without work_item binding")
        s.add_argument("--require-binding", action="store_true",
                       help="refuse to start unless --work-item or --adhoc is given")
        s.add_argument("--pool", help="use this pool instead of selecting one")
        s.add_argument("--impl-host", help="host of the implementer, for cross-host review")
        s.add_argument("--tools", default="", help="comma-separated tools for the run")
        s.add_argument("--write", action=argparse.BooleanOptionalAction, default=None,
                       help="may the run edit files (default: yes for implement and chore, else no)")
        s.add_argument("--timeout", type=int, help="seconds before the run is killed (default 3600)")
        s.add_argument("--deps", action="append", default=[],
                       help="upstream dependency run_id(s) (comma-separated or repeated)")
        s.add_argument("--parent-run", help="optional parent run_id for intra-run DAG grouping")
        s.add_argument("--retry-request", dest="retry_request",
                       help="explicit idempotency key; repeating with the same payload replays the first result")
        if rcmd == "start":
            s.add_argument("--out", help="write the agent's final text to this file (e.g. an off-host review)")
            s.add_argument("--dry-run", action="store_true", help="show the choice; start nothing, write nothing")
            s.add_argument("--run-id", help="adopt this running row (the autopilot tick claims it first)")
            s.add_argument("--nonce", help="the launch nonce the tick stored on that row (required with --run-id)")
            s.add_argument("--enqueue", action="store_true",
                           help="create the row as queued without launching immediately")
    s = rsub.add_parser("resume", help="resume a running row's session with a prompt (the autopilot tick claims it)")
    s.add_argument("--run-id", required=True)
    s.add_argument("--nonce", required=True, help="the launch nonce the tick stored on that row")
    s.add_argument("--prompt-file", required=True, help="file holding the resume prompt")
    s.add_argument("--reason", help="why the tick resumes it (crash, answer, message, retry, follow_up); only "
                                    "crash is checked against the pool's health")
    s = rsub.add_parser("resume-due", help="resume one due quota-waiting run in its pinned pool and session")
    s.add_argument("--dry-run", action="store_true", help="list what is due; resume nothing")
    s = rsub.add_parser("send", help="queue a message or follow-up continuation for a run (including settled runs)")
    s.add_argument("run_id")
    s.add_argument("--text", required=True, help="the message (the same text sent twice before delivery is queued once)")
    s.add_argument("--retry-request", dest="retry_request",
                   help="explicit idempotency key; repeating with the same payload replays the first result")
    s = rsub.add_parser("stop", help="stop a running run (verified pid and start time) and mark it manual; no-op otherwise")
    s.add_argument("run_id")
    s.add_argument("--retry-request", dest="retry_request",
                   help="explicit idempotency key; repeating with the same payload replays the first result")
    s = rsub.add_parser("abandon", help="fence a run assignment as abandoned without killing its process")
    s.add_argument("run_id")
    s.add_argument("--reason", default="", help="reason for abandoning the run")
    s.add_argument("--retry-request", dest="retry_request",
                   help="explicit idempotency key; repeating with the same payload replays the first result")
    s = rsub.add_parser("release", help="post-settlement cleanup for a finished, settled, or abandoned run")
    s.add_argument("run_id")
    s.add_argument("--retry-request", dest="retry_request",
                   help="explicit idempotency key; repeating with the same payload replays the first result")
    s = rsub.add_parser("retry", help="re-queue a failed, manual or interrupted run for the tick to resume")
    s.add_argument("run_id")
    s.add_argument("--retry-request", dest="retry_request",
                   help="explicit idempotency key; repeating with the same payload replays the first result")
    s = rsub.add_parser("request-show", help="read-only lookup of an idempotent mutation request by id")
    s.add_argument("request_id", help="the --retry-request id to inspect")
    s = rsub.add_parser("list", help="list runs")
    s.add_argument("--status", help="only runs in this status")
    s.add_argument("--limit", type=int, default=50)

    app = sub.add_parser("autopilot", help="unattended start, resume and status (docs/design/autopilot-and-hitl-loop.md)")
    apsub = app.add_subparsers(dest="apcmd", required=True)
    s = apsub.add_parser("tick", help="one tick: wake files, liveness, HITL defaults, resumes, new work (exit 0 when busy)")
    s.add_argument("--work-item", dest="work_item_ref", help="start new work for this work item (id or alias) only")
    s = apsub.add_parser("status", help="admission, slots, runs by status, open HITL items; writes nothing")
    s.add_argument("--json", action="store_true", help="accepted for symmetry; output is always the JSON envelope")
    s = apsub.add_parser("history", help="read-only summary and export of scheduling history metrics")
    s.add_argument("--window-min", type=int, default=scheduling_history.DEFAULT_WINDOW_MIN,
                   help="aggregation window in minutes (default: 1440)")
    s.add_argument("--export", action="store_true", help="include raw history records in the JSON output")
    s.add_argument("--limit", type=int, help="with --export: return only the newest N records")
    s = apsub.add_parser("trigger", help="print, install, inspect, or uninstall the platform job that runs the tick")
    tg = s.add_mutually_exclusive_group()
    tg.add_argument("--print", dest="print_job", action="store_true",
                    help="print the rendered job text without installing it")
    tg.add_argument("--install", dest="install_job", action="store_true",
                    help="explicitly install and load the managed platform trigger")
    tg.add_argument("--uninstall", dest="uninstall_job", action="store_true",
                    help="unload and remove managed platform trigger(s)")
    tg.add_argument("--status", dest="status_job", action="store_true",
                    help="inspect installed managed platform trigger(s)")
    s.add_argument("--no-load", action="store_true",
                   help="with --install: write the trigger file without loading it into the scheduler")
    s.add_argument("--label", help="with --install or --uninstall: target a specific trigger label")

    s = sub.add_parser("status", help="one read-only snapshot of admission, slots, runs, HITL, intake, "
                                      "iterations, leases and quota; writes nothing, no sync")
    s.add_argument("--full", action="store_true", help="list every open intake item (default: 25 per state)")
    s.add_argument("--view", choices=("snapshot", "dashboard"), default="snapshot",
                   help="output view: raw snapshot (default) or unified dashboard view-model")
    wp = sub.add_parser("workbench", help="the workbench page and local dashboard server")
    wsub = wp.add_subparsers(dest="wbcmd", required=True)
    s = wsub.add_parser("render", help="render the `status` snapshot through the installed workbench renderer")
    s.add_argument("--out", help="page path (default: <state-root>/workbench/workbench.md)")
    s = wsub.add_parser("serve", help="run the localhost HTTP + SSE workbench dashboard server")
    s.add_argument("--host", default=workbench_server.DEFAULT_HOST, help="bind address (default: 127.0.0.1)")
    s.add_argument("--port", type=int, default=workbench_server.DEFAULT_PORT, help="listen port (default: 7742)")
    s.add_argument("--allow-non-loopback", action="store_true",
                   help="allow binding to a non-loopback host (requires --token or LOOME_WORKBENCH_TOKEN)")
    s.add_argument("--token", help="bearer token for HTTP/SSE/action auth (or set LOOME_WORKBENCH_TOKEN)")

    mp = sub.add_parser("metrics", help="incremental transcript telemetry: duration breakdown, tok/s, p50/p95, TPM, anomalies")
    mp.add_argument("--window-min", type=int, default=60, help="aggregation window in minutes (default: 60)")
    mp.add_argument("--active-min", type=int, default=15, help="active session window in minutes (default: 15)")
    mp.add_argument("--host", help="filter metrics to one host adapter name")
    mp.add_argument("--no-refresh", action="store_true", help="skip incremental JSONL scan and read cached SQLite only")
    mp.add_argument("--no-sysmon", action="store_true", help="omit system resource monitoring snapshot")
    mp.add_argument("--db-path", help="override SQLite telemetry cache path")

    stp = sub.add_parser("stops", help="stop control: a work item stops only at a hard HITL gate or when done "
                                       "(docs/design/stop-control.md)")
    stsub = stp.add_subparsers(dest="stcmd", required=True)
    for action, description in (
        ("track", "Bind authorized work to an open work item, or create a work item or child task."),
        ("progress", "Record evidence and the next step for a tracked session. No merge or release."),
    ):
        s = stsub.add_parser(action, help=description, description=description,
                             epilog="Exit 0 success, 1 blocked or invalid state, 2 usage, 3 record conflict.")
        s.add_argument("--session", help="session ID from the hook (default: host environment)")
        s.add_argument("--dry-run", action="store_true", help="preview without writing records or bindings")
        if action == "track":
            target = s.add_mutually_exclusive_group(required=True)
            target.add_argument("--work-item", help="reuse a work_item ref, including a qualified number")
            target.add_argument("--title", help="new work_item title, sanitized for the project store")
            s.add_argument("--parent", help="create a child task work_item under this parent work_item")
            s.add_argument("--criterion", action="append", default=[], help="acceptance criterion (repeatable)")
            s.add_argument("--role", choices=("owner", "worker", "report"), default="owner",
                           help="owner (default), delegated worker on an owner's work item, or user-limited report")
        else:
            s.add_argument("work_item", help="the tracked work item ref")
            s.add_argument("--stage", choices=stops_mod.store.WORK_STAGES, required=True)
            s.add_argument("--case", default="default", help="stable case ID for failure, fix and retest")
            s.add_argument("--evidence", required=True, help="short sanitized result or proof reference")
            s.add_argument("--gate", choices=stops_mod.store.GATES, help="required when blocked")
            s.add_argument("--met", action="append", default=[], help="verified criterion ID, repeatable")
            s.add_argument("--handle", help="structured handoff handle (dispatch/run/session/task id) for delegated")
            s.add_argument("--retry-condition", help="structured retry condition for pending_dispatch")
            s.add_argument("--queued-ref", help="optional queued work ref for pending_dispatch")
    s = stsub.add_parser("bind", help="bind a session to a work item")
    s.add_argument("work_item")
    s.add_argument("--session", help="the host's session id, as its hooks report it")
    s.add_argument("--cwd", help="the session's working directory (a worktree); its sessions are bound on first sight")
    s.add_argument("--desktop-session", help="the id the host's session list and send tool use, for the watchdog")
    s = stsub.add_parser("unbind", help="remove a work item's session bindings")
    s.add_argument("work_item")
    s = stsub.add_parser("lookup", help="the work item a session is bound to; writes nothing")
    s.add_argument("--session")
    s.add_argument("--cwd")
    s = stsub.add_parser("ready", help="mark a work item ready to run; refused without acceptance criteria")
    s.add_argument("work_item")
    s.add_argument("--criterion", action="append", default=[], help="one acceptance criterion (repeatable); "
                   "default: the `acceptance` list of the item's record")
    s = stsub.add_parser("criteria", help="record which acceptance criteria are met")
    s.add_argument("work_item")
    s.add_argument("--met", action="append", default=[], help="criterion id, e.g. AC1 (repeatable)")
    s.add_argument("--unmet", action="append", default=[], help="criterion id (repeatable)")
    s = stsub.add_parser("done", help="mark a work item done; refused while a criterion is unmet")
    s.add_argument("work_item")
    s = stsub.add_parser("pause", help="the user paused the work item: every stop is a hard gate until --off")
    s.add_argument("work_item")
    s.add_argument("--off", action="store_true", help="clear the pause")
    s = stsub.add_parser("mode", help="show the mode per avoidable cause, or set one (observe records, enforce bounces)")
    s.add_argument("cause", nargs="?", choices=stops_mod.store.CAUSES)
    s.add_argument("mode", nargs="?", choices=stops_mod.store.MODES)
    s = stsub.add_parser("ask", help="open a hard-gate HITL item for a work item (the legal way to stop for a person)")
    s.add_argument("work_item")
    s.add_argument("--gate", required=True)
    s.add_argument("--title", required=True)
    s.add_argument("--body", default="")
    s.add_argument("--choice", action="append", default=[])
    s.add_argument("--recommended")
    s = stsub.add_parser("report", help="stops per work item and per cause: done, hitl, avoidable, would-bounce")
    s.add_argument("--days", type=int, help="only the last N days")
    s.add_argument("--work-item", help="only this work item")
    s = stsub.add_parser("proposals", help="permission-rule proposals from an audit result; applies nothing")
    s.add_argument("--audit", required=True, help="the audit output directory, or its permissions.json")
    s = stsub.add_parser("watchdog", help="bound sessions that should run but are stopped, with resume messages")
    s.add_argument("--session", action="append", default=[], metavar="ID=STATE",
                   help="a session and its state from the host's session list (repeatable)")
    s.add_argument("--mark", action="store_true", help="record the listed resumes (counts toward the resume cap)")
    s = stsub.add_parser("index", help="refresh the issue index automatic binding reads (from the record store)")
    s = stsub.add_parser("backfill", help="bind the sessions that already exist, the way a new session is bound")
    s.add_argument("--days", type=int, default=3, help="sessions active in the last N days (default 3)")
    s = stsub.add_parser("task", help="print the prompt of a host scheduled task (never creates it)")
    s.add_argument("--print", dest="task_name", required=True, choices=stops_mod.TASKS)
    s = stsub.add_parser("checkpoint", help="write, inspect, list, or resolve a structured stop checkpoint")
    s.add_argument("--work-item", help="bound work item ref")
    s.add_argument("--issue", help="alias for --work-item")
    s.add_argument("--session", help="session ID (used for unbound session-<id> checkpoints)")
    s.add_argument("--summary", help="short progress summary (G1-redacted)")
    s.add_argument("--done", action="append", default=[], help="completed item (repeatable)")
    s.add_argument("--remaining", action="append", default=[], help="remaining action item (repeatable)")
    s.add_argument("--follow-up", action="append", default=[], help="deferred follow-up suggestion (repeatable)")
    s.add_argument("--next", dest="next_step", default="", help="next command or prompt for recovery")
    s.add_argument("--cwd", help="working directory to inspect git state (default: current directory)")
    s.add_argument("--show", action="store_true", help="show the checkpoint for the target")
    s.add_argument("--list", action="store_true", help="list open checkpoints")
    s.add_argument("--all", action="store_true", help="with --list, include resolved checkpoints")
    s.add_argument("--resolve", action="store_true", help="mark the target checkpoint as resolved")
    s = stsub.add_parser("diagnose", help="list failure-triage records or queue on-demand diagnosis for a ref")
    s.add_argument("ref", nargs="?", help="work item ref, failure key, checkpoint ref, or run ID")
    s.add_argument("--list", action="store_true", help="list failure-triage records")
    s.add_argument("--all", action="store_true", help="include resolved failure-triage records")
    s.add_argument("--status", action="store_true", help="summarize failure-triage status")
    s = stsub.add_parser("resume-prompt", help="print a redacted resume prompt from checkpoint and diagnosis")
    s.add_argument("ref", help="work item ref, checkpoint ref, failure key, or session-<id>")
    s = stsub.add_parser("audit", help="Phase 2 prose-leak auditor: status, run payload, label, or set mode")
    asub = s.add_subparsers(dest="acmd", required=True)
    as_st = asub.add_parser("status", help="show precision and per-subcause stats (read-only)")
    as_st.add_argument("--days", type=int, help="only the last N days")
    as_st.add_argument("--work-item", help="filter stats to this work item")
    as_run = asub.add_parser("run", help="execute an ephemeral async audit payload file and remove it")
    as_run.add_argument("run_file", help="path to pending audit payload JSON inside auditor-pending/")
    as_lbl = asub.add_parser("label", help="record ground-truth label (tp|fp) for an audit_id")
    as_lbl.add_argument("label_id", help="audit_id to label")
    as_lbl.add_argument("label_val", choices=["tp", "fp"], help="ground-truth label")
    as_lbl.add_argument("--note", default="", help="optional note for label")
    as_mode = asub.add_parser("mode", help="set sub-cause mode (observe|enforce); enforce requires >=95% precision")
    as_mode.add_argument("subcause", help="sub-cause name")
    as_mode.add_argument("mode_val", choices=["observe", "enforce"], help="target mode")
    as_mode.add_argument("--force", action="store_true", help="override precision gate when setting mode")

    tp = sub.add_parser("test", help="a work item's tests: select, run, record, status (docs/tests.md)")
    tsub = tp.add_subparsers(dest="tcmd", required=True)

    def selection(s):
        s.add_argument("--repo", required=True, help="logical repo in delivery.tests")
        s.add_argument("--root", help="the repo's checkout (default: current git top level)")
        g = s.add_mutually_exclusive_group(required=True)
        g.add_argument("--item", help="iteration or task: tests that name it or its tasks")
        g.add_argument("--diff", metavar="BASE", help="tests affected by changes since BASE")
        g.add_argument("--full", action="store_true", help="the whole suite")

    s = tsub.add_parser("select", help="which tests to run, and the command; writes nothing")
    selection(s)
    s = tsub.add_parser("run", help="select, run, and record a testrun")
    selection(s)
    s.add_argument("--for", dest="verifies", action="append", metavar="REF",
                   help="item the run verifies (default: --item); repeatable")
    s.add_argument("--expect", choices=("pass", "fail"), default="pass",
                   help="fail: a bug's reproduction run before the fix")
    s.add_argument("--trigger", choices=("dev", "review", "merge", "release", "schedule", "manual"))
    s.add_argument("--transcript", help="session or transcript reference")
    s.add_argument("--by")
    s.add_argument("--timeout", type=int, help="seconds")
    s = tsub.add_parser("record", help="record a run made elsewhere (CI, a test environment, by hand)")
    s.add_argument("--repo", required=True)
    s.add_argument("--for", dest="verifies", action="append", required=True, metavar="REF")
    s.add_argument("--mode", choices=("item", "diff", "full"), default="item")
    s.add_argument("--command", required=True, help="what was run, or how (e.g. a CI job URL)")
    s.add_argument("--outcome", required=True, choices=testing.OUTCOMES)
    s.add_argument("--expect", choices=("pass", "fail"), default="pass")
    for key in testing.COUNT_KEYS:
        s.add_argument(f"--{key}", type=int)
    s.add_argument("--commit")
    s.add_argument("--env", help="where it ran, e.g. test environment and version")
    s.add_argument("--log", help="path or URL of the full output")
    s.add_argument("--root", help="the repo's checkout that holds --commit (default: current git top level)")
    s.add_argument("--trigger", choices=("dev", "review", "merge", "release", "schedule", "manual"))
    s.add_argument("--transcript")
    s.add_argument("--by")
    s = tsub.add_parser("status", help="the item's tests, criteria and runs against the rubric")
    s.add_argument("item")
    s.add_argument("--repo", help="also scan this repo's tests for the item")
    s.add_argument("--root")
    s = tsub.add_parser("policy", help="the repo's full-suite policy, and whether a trigger needs it")
    s.add_argument("--repo", required=True)
    s.add_argument("--trigger", choices=("merge", "schedule", "manual"))
    s = tsub.add_parser("trigger", help="print-only setup for scheduled full-suite runs (never installs OS jobs)")
    s.add_argument("--repo", required=True, help="logical repo in delivery.tests")
    s.add_argument("--mode", choices=testing.TEST_TRIGGERS, default=testing.DEFAULT_TEST_TRIGGER,
                   help=f"trigger mode (default: {testing.DEFAULT_TEST_TRIGGER})")
    s.add_argument("--repo-dir", help="repository path to include in the printed prompt or schedule entry")

    pp = sub.add_parser("pipeline", help="automatic feedback chain configuration and status")
    psub = pp.add_subparsers(dest="pcmd", required=True)
    psub.add_parser("status", help="show resolved pipeline stages, modes, sources and config errors")

    sp = sub.add_parser("signals", help="feedback signal event log: import, group, prune")
    ssub = sp.add_subparsers(dest="scmd", required=True)
    s = ssub.add_parser("import", help="import signal events from a JSONL file (redacted and deduplicated)")
    s.add_argument("--from", dest="src", required=True, help="source JSONL path")
    s.add_argument("--retention-days", type=int, default=signals_mod.RETENTION_DAYS)
    s = ssub.add_parser("group", help="rebuild fingerprint groups and evaluate thresholds")
    s.add_argument("--window-days", type=int)
    s.add_argument("--group-count", type=int)
    s.add_argument("--group-sessions", type=int)
    s.add_argument("--write", action="store_true", help="persist groups.json index in state root")
    s = ssub.add_parser("prune", help="delete signal events older than N days (default 90)")
    s.add_argument("--days", type=int, default=signals_mod.RETENTION_DAYS)

    op = sub.add_parser("observe", help="machine-local private observation staging queue")
    osub = op.add_subparsers(dest="ocmd", required=True)
    s = osub.add_parser("add", help="stage a redacted observation with deterministic fingerprint dedup")
    s.add_argument("--kind", required=True, choices=observations_mod.KINDS)
    s.add_argument("--summary", required=True, help="concise finding summary (redacted)")
    s.add_argument("--source", choices=observations_mod.SOURCES, default="observation")
    s.add_argument("--owner", dest="suggested_owner", choices=observations_mod.OWNERS, default="project")
    s.add_argument("--severity", choices=observations_mod.SEVERITIES, default="medium")
    s.add_argument("--evidence", dest="evidence_ref", default="", help="commit SHA, session ID, file path, or doc anchor")
    s.add_argument("--repo", action="append", help="affected repo name (repeatable)")
    s.add_argument("--scope", action="append", metavar="REPO:GLOB", help="affected scope (repeatable)")
    s.add_argument("--fingerprint", help="optional explicit fingerprint override")
    s.add_argument("--at", help="optional ISO-8601 UTC timestamp")
    s.add_argument("--force", action="store_true", help="ignore active rejection suppression cooldown")

    s = osub.add_parser("list", help="list staged observations")
    s.add_argument("--status", action="append", choices=observations_mod.STATUSES)
    s.add_argument("--kind", action="append", choices=observations_mod.KINDS)
    s.add_argument("--owner", action="append", choices=observations_mod.OWNERS)
    s.add_argument("--severity", action="append", choices=observations_mod.SEVERITIES)
    s.add_argument("--repo", action="append")
    s.add_argument("--limit", type=int)

    s = osub.add_parser("update-status", help="update the status of a staged observation")
    s.add_argument("id", help="observation ID (obs-...) or unique fingerprint")
    s.add_argument("--status", required=True, choices=observations_mod.STATUSES)
    s.add_argument("--reason", default="", help="optional reason for transition (redacted)")
    s.add_argument("--promoted-to", default="", help="target record ref when promoted (e.g. D-12, IN-...)")
    s.add_argument("--suppress", action="store_true", help="with dropped: record 30-day suppression cooldown")
    s.add_argument("--cooldown-days", type=int, default=observations_mod.SUPPRESSION_COOLDOWN_DAYS)

    s = osub.add_parser("drop", help="mark a staged observation as dropped (alias for update-status --status dropped)")
    s.add_argument("id", help="observation ID (obs-...) or unique fingerprint")
    s.add_argument("--reason", default="", help="optional drop/rejection reason (redacted)")
    s.add_argument("--suppress", action="store_true", help="record 30-day suppression cooldown")
    s.add_argument("--cooldown-days", type=int, default=observations_mod.SUPPRESSION_COOLDOWN_DAYS)

    s = osub.add_parser("promote", help="mark a staged observation as promoted")
    s.add_argument("id", help="observation ID (obs-...) or unique fingerprint")
    s.add_argument("--to", dest="promoted_to", default="", help="target record ref (e.g. D-12, IN-...)")
    s.add_argument("--reason", default="", help="optional promotion note (redacted)")

    s = osub.add_parser("prune", help="delete staged observations older than N days (default 90)")
    s.add_argument("--days", type=int, default=observations_mod.RETENTION_DAYS)

    ap = sub.add_parser("assets", help="sidecar asset registry, stock scan, private read telemetry, and git anchor drift")
    asub = ap.add_subparsers(dest="acmd", required=True)

    def _add_asset_root_args(sp):
        sp.add_argument("--project-root", help="project repository root (default: git toplevel or cwd)")
        sp.add_argument("--registry", help="override registry path (default: <project>/.loome/asset-registry.jsonl)")

    s = asub.add_parser("scan", help="zero-invasion scan of existing docs, rules, and checks")
    _add_asset_root_args(s)
    s.add_argument("--register-stock", action="store_true",
                   help="register newly discovered assets as origin=stock in the sidecar registry")
    s.add_argument("--doc-dir", action="append", help="doc directory to scan relative to project root (repeatable)")
    s.add_argument("--rule-file", action="append", help="rule file to scan relative to project root (repeatable)")
    s.add_argument("--no-checks", action="store_true", help="skip reading kind=check entries from records.loome.jsonl")
    s.add_argument("--telemetry-enabled-at", help="optional ISO-8601 UTC telemetry enablement watermark")

    s = asub.add_parser("register", help="register a single asset (default origin=incremental)")
    _add_asset_root_args(s)
    s.add_argument("--path", dest="path_or_ref", required=True, help="canonical relative path or check ref")
    s.add_argument("--type", dest="asset_type", required=True, choices=assets_mod.ASSET_TYPES)
    s.add_argument("--origin", choices=assets_mod.ORIGINS, default="incremental")
    s.add_argument("--status", choices=assets_mod.STATUSES)
    s.add_argument("--anchor", action="append", help="code/doc anchor path relative to project root (repeatable)")
    s.add_argument("--origin-signal-fingerprint", default="", help="motivating signal fingerprint for rules")
    s.add_argument("--baseline-commit", help="optional baseline git commit SHA")
    s.add_argument("--verified-commit", help="optional verified git commit SHA")

    s = asub.add_parser("list", help="list registered assets")
    _add_asset_root_args(s)
    s.add_argument("--type", action="append", choices=assets_mod.ASSET_TYPES)
    s.add_argument("--origin", action="append", choices=assets_mod.ORIGINS)
    s.add_argument("--status", action="append", choices=assets_mod.STATUSES)

    s = asub.add_parser("transition", help="transition an asset through the AssetHealth state machine")
    _add_asset_root_args(s)
    s.add_argument("id", help="asset_id or path_or_ref")
    s.add_argument("--to", dest="target_status", required=True, choices=assets_mod.STATUSES)
    s.add_argument("--confirm", action="store_true", help="required when transitioning to retired")
    s.add_argument("--reason", default="", help="optional transition reason")
    s.add_argument("--verified-commit", help="optional verified git commit SHA to record")
    s.add_argument("--refresh-verified", action="store_true", help="refresh verified_commit to HEAD")

    s = asub.add_parser("drift", help="host-independent git anchor drift check")
    _add_asset_root_args(s)
    s.add_argument("--asset", action="append", help="filter by asset_id or path_or_ref (repeatable)")
    s.add_argument("--head", default="HEAD", help="target git ref to diff against (default: HEAD)")
    s.add_argument("--mark-suspect", action="store_true", help="transition drifted active assets to suspect")

    s = asub.add_parser("record-read", help="append a deduplicated managed-asset read event to private telemetry")
    _add_asset_root_args(s)
    s.add_argument("--host", required=True, help="source host identifier")
    s.add_argument("--session", dest="session_id", required=True, help="session identifier")
    s.add_argument("--tool-call-id", required=True, help="tool call ID or step index")
    s.add_argument("--path", dest="path_or_ref", required=True, help="managed path or asset_id")
    s.add_argument("--access-kind", choices=assets_mod.ACCESS_KINDS, default="direct")
    s.add_argument("--at", help="optional ISO-8601 UTC timestamp")

    s = asub.add_parser("health", help="show AssetHealth summary split between Stock Health and Incremental Delta")
    _add_asset_root_args(s)
    s.add_argument("--telemetry-enabled-at", help="optional ISO-8601 UTC override for cold-start watermark")

    s = asub.add_parser(
        "evaluate-rules",
        help="evaluate managed prompt rules using the four-signal B1 attribution pipeline (read-only by default)",
    )
    _add_asset_root_args(s)
    s.add_argument("--metrics", help="optional JSON file mapping asset_id or path_or_ref to rule lifecycle metrics")
    s.add_argument("--budget-chars", type=int, default=assets_mod.DEFAULT_RULE_BUDGET_CHARS)
    s.add_argument("--budget-tokens", type=int, default=assets_mod.DEFAULT_RULE_BUDGET_TOKENS)
    s.add_argument("--warning-ratio", type=float, default=assets_mod.DEFAULT_BUDGET_WARNING_RATIO)
    s.add_argument("--shadow-min-days", type=int, default=assets_mod.DEFAULT_SHADOW_MIN_DAYS)
    s.add_argument("--shadow-max-days", type=int, default=assets_mod.DEFAULT_SHADOW_MAX_DAYS)
    s.add_argument("--quiet-days", type=int, default=assets_mod.DEFAULT_QUIET_DAYS)
    s.add_argument(
        "--apply",
        action="store_true",
        help="opt-in: apply only reversible transitions (never retires automatically)",
    )

    dp = sub.add_parser("digest", help="route staged observations into unified Digest output (B4 V3_two_stage_split)")
    dp.add_argument("--owner", action="append", choices=observations_mod.OWNERS)
    dp.add_argument("--limit", type=int)
    dp.add_argument("--write", action="store_true", help="persist <state-root>/feedback/last-digest.json (mode 0600)")

    cp = sub.add_parser("checks", help="derived checks: add, transition, sync, select, record, verify")
    csub = cp.add_subparsers(dest="ccmd", required=True)

    s = csub.add_parser("add", help="create a draft check derived from decisions, ACs or signal groups")
    s.add_argument("--kind", required=True, choices=checks_mod.KINDS)
    s.add_argument("--title", required=True)
    s.add_argument("--statement", required=True, help="pass condition ('passes when …')")
    s.add_argument("--level", choices=checks_mod.LEVELS, default="must-fix")
    s.add_argument("--when", action="append", choices=checks_mod.WHEN_CODES)
    s.add_argument("--derived-from", dest="derived_from", action="append", required=True,
                   help="upstream D-…, <item>.ACn, or fp:<fingerprint> (repeatable)")
    s.add_argument("--scope", dest="scopes", action="append", metavar="REPO:GLOB",
                   help="override inherited scopes (repeatable)")
    s.add_argument("--impl", help="where the check lives (string, JSON, or @file)")
    s.add_argument("--oracle-evidence", dest="oracle_evidence",
                   help="red run TR-…, killed mutant, or guard examples (string, JSON, or @file)")
    s.add_argument("--verify", choices=checks_mod.VERIFY_MODES,
                   help="rubric checks: agent (default; an independent agent verifies and records evidence) "
                        "or manual (a person's verdict; needs --manual-reason)")
    s.add_argument("--manual-reason", dest="manual_reason",
                   help="with --verify manual: why an agent cannot verify it")
    s.add_argument("--guard-target", choices=(*checks_mod.SENSITIVE_GUARD_TARGETS, "lint", "other"),
                   help="for guards: target area (permissions, hooks, always-on-rules, lint, other)")

    s = csub.add_parser("transition", help="move a check between draft, active, suspect and retired")
    s.add_argument("ref", help="check alias or ID")
    s.add_argument("--status", required=True, choices=checks_mod.STATUSES)
    s.add_argument("--approved-by", help="independent reviewer or person approving activation")
    s.add_argument("--approval-words", help="person's approval words when person approval is required")
    s.add_argument("--oracle-evidence", dest="oracle_evidence",
                   help="oracle evidence to record before activation (string, JSON, or @file)")
    s.add_argument("--reason", help="retirement or suspect reason")

    s = csub.add_parser("sync", help="run mechanical check transitions (source_rev/supersede -> suspect) and probation")
    s.add_argument("--dry-run", action="store_true", help="report changes without mutating records")

    s = csub.add_parser("select", help="select active checks and scoped decisions for a diff, paths or item")
    s.add_argument("--repo", help="logical repo name (required with --diff)")
    s.add_argument("--diff", metavar="BASE", help="select checks covering files changed since BASE")
    s.add_argument("--head", dest="head_ref", help="target commit/branch to compare against BASE (default: HEAD)")
    s.add_argument("--root", help="repo checkout path (default: current git top level)")
    s.add_argument("--path", action="append", metavar="REPO:PATH", help="changed path (repeatable)")
    s.add_argument("--item", help="iteration or task ref")

    s = csub.add_parser("record", help="record check results from findings JSONL or an explicit check outcome")
    s.add_argument("--from", dest="from_findings", help="structured findings JSONL file")
    s.add_argument("--check", dest="check_ref", help="check alias or ID")
    s.add_argument("--outcome", choices=("passed", "failed", "waived"))
    s.add_argument("--acted", action="store_true", help="with failed: finding was fixed/acted on")
    s.add_argument("--ignored", action="store_true", help="with failed: finding was ignored")
    s.add_argument("--testrun", help="testrun alias (TR-…) backing a test check")
    s.add_argument("--commit", help="commit SHA the result applies to")
    s.add_argument("--waived-by", help="decided decision ref waiving a finding")
    s.add_argument("--reason", help="reason for waiver or non-action")
    s.add_argument("--by", help="reviewer or actor recording the result")
    s.add_argument("--evidence", help="gate-evidence.json to record results into")
    s.add_argument("--repo", help="with --check on a manual check: take --commit from this repo's HEAD")
    s.add_argument("--root", help="repo checkout path (default: current git top level) for --repo")
    s.add_argument("--proof", action="append",
                   help="evidence for a passing verdict: screenshot/log path, TR-… alias or URL (repeatable; "
                        "required when the check is verified by an agent)")
    s.add_argument("--approval-words", dest="approval_words",
                   help="the person's own words approving a manual check (required for its passing verdict)")

    s = csub.add_parser("verify", help="verify selected checks before merge (MC-1..MC-6)")
    s.add_argument("--repo", help="logical repo name (required with --diff)")
    s.add_argument("--diff", metavar="BASE", help="verify checks covering files changed since BASE")
    s.add_argument("--head", dest="head_ref", help="target commit/branch to verify against BASE (default: HEAD)")
    s.add_argument("--root", help="repo checkout path (default: current git top level)")
    s.add_argument("--path", action="append", metavar="REPO:PATH", help="changed path (repeatable)")
    s.add_argument("--item", help="iteration or task ref")
    s.add_argument("--evidence", help="gate-evidence.json to read results from and write MC-5 checks key to")
    s.add_argument("--findings", action="append", help="structured findings JSONL file (repeatable)")
    s.add_argument("--results", help="JSON map (or @file) of check results {CK-...: {outcome, ...}}")

    fp = sub.add_parser("feedback", help="automatic feedback chain maintenance: reconcile, draft, send")
    fsub = fp.add_subparsers(dest="fcmd", required=True)
    s = fsub.add_parser("reconcile", help="collect signals, group, update telemetry intake, sync checks, list next_actions")
    s.add_argument("--retention-days", type=int, default=signals_mod.RETENTION_DAYS)
    s.add_argument("--since-days", type=int,
                   help="one-off backfill: read session transcripts this many days back (default: window_days; more than the retention adds nothing)")
    s.add_argument("--notify", action="store_true",
                   help="after reconciling, tell the owner (one HITL notice) about actionable items not notified before")
    s.add_argument("--no-trigger-gc", action="store_true",
                   help="skip pruning expired trigger-*.{json,lock,status.json} files")
    s = fsub.add_parser("digest", help="plan or apply idle low-priority (P3) backlog digestion without HITL notices")
    s.add_argument("--batch-size", type=int, default=feedback_mod.DEFAULT_DIGEST_BATCH_SIZE,
                   help="max items per P3 batch work item")
    s.add_argument("--max-batches", type=int, default=1,
                   help="max P3 batch work items to enqueue per track when applying")
    s.add_argument("--apply", action="store_true",
                   help="auto-reconfirm cleared suspect checks and enqueue P3 batch work items (dry-run by default)")
    s.add_argument("--no-trigger-gc", action="store_true",
                   help="skip pruning expired trigger-*.{json,lock,status.json} files")
    s = fsub.add_parser("notify", help="open one owner notice with a given body (a digest) through the HITL outlets")
    s.add_argument("--body-file", required=True, help="Markdown/text file holding the notice body")
    s.add_argument("--title", help="notice title (default: feedback digest)")
    s = fsub.add_parser("draft", help="write a redacted Markdown issue/comment draft for a harness signal group")
    s.add_argument("fingerprint", help="signal group fingerprint (bare or fp:<fingerprint>)")
    s.add_argument("--title", help="override draft title (redacted)")
    s.add_argument("--extension", help="installed user extension name (routes destination to its source git repo)")
    s.add_argument("--field", action="append", metavar="KEY=VALUE",
                   help="fill a skill-declared feedback field (repeatable; redacted)")
    s = fsub.add_parser("send", help="file a confirmed feedback draft via gh/glab and record its issue link")
    s.add_argument("fingerprint", help="signal group fingerprint (bare or fp:<fingerprint>)")
    s.add_argument("--confirm", action="store_true",
                   help="required: confirm the person reviewed the exact draft before sending (PV-5)")
    s.add_argument("--draft", help="explicit draft Markdown path inside <state-root>/feedback/drafts/")
    s.add_argument("--draft-sha256", help="SHA-256 of an edited draft confirmed by the person")
    s.add_argument("--dry-run", action="store_true", help="show tracker command without executing it")
    s = fsub.add_parser("record", help="record a draft filed in the browser after `feedback send` returned action gui")
    s.add_argument("fingerprint", help="signal group fingerprint (bare or fp:<fingerprint>)")
    s.add_argument("--confirm", action="store_true", help="required: the draft was filed as confirmed")
    s.add_argument("--issue-url", help="URL of the issue the person filed")
    s.add_argument("--comment-url", help="URL of the comment the person posted on the recorded issue")

    pm_epilog = "Exit codes: 0 ok, 1 error/state, 2 usage, 3 merge conflict."
    pmp = sub.add_parser(
        "personal-main",
        help="personal main branch (<prefix>/<user>/master): status, rebuild and auto-push",
        epilog=pm_epilog,
    )
    pmsub = pmp.add_subparsers(dest="pmcmd", required=True)

    def _pm_common(sp):
        sp.add_argument("--repo", help="target git repo path (default: current directory)")
        sp.add_argument("--remote", default="origin", help="remote name (default: origin)")
        sp.add_argument("--base", help="upstream base ref (default: auto-detect origin/HEAD, main, master)")
        sp.add_argument("--prefix", help="branch prefix (default: config or 'loome')")
        sp.add_argument("--user", help="username segment (default: config or git user.email prefix)")
        sp.add_argument(
            "--branch", action="append",
            help="specific branch to integrate (repeatable; replaces auto-discovery when given)",
        )

    _pm_common(pmsub.add_parser(
        "status", help="inspect personal main branch and unmerged work (read-only)", epilog=pm_epilog,
    ))
    s = pmsub.add_parser(
        "sync",
        help="rebuild <prefix>/<user>/master from upstream main + unmerged branches and push",
        epilog=pm_epilog,
    )
    _pm_common(s)
    s.add_argument("--dry-run", action="store_true", help="print sync plan without changing refs or pushing")
    s.add_argument("--no-fetch", action="store_true", help="skip git fetch before rebuilding")
    s.add_argument("--no-push", action="store_true", help="rebuild locally without pushing to remote")
    s.add_argument("--archive", action="store_true", help="tag previous personal main tip under archive/<user>/master/<UTC>-<sha7>")

    br_epilog = "Exit codes: 0 ok, 1 error/state or not confirmed yet (error.hitl), 2 usage, 3 some items failed (error.results)."
    brsub = sub.add_parser(
        "branches", help="local branches and worktrees: overview per requirement, safe cleanup, restore", epilog=br_epilog,
    ).add_subparsers(dest="brcmd", required=True)

    def _br_exclude(sp):
        sp.add_argument("--exclude-branch", action="append", metavar="[REPO:]GLOB", help="never offer these branches (repeatable)")
        sp.add_argument("--exclude-path", action="append", metavar="DIR", help="never offer worktrees at or under DIR (repeatable)")

    s = brsub.add_parser("overview", help="one row per requirement: behind/ahead, pushed, session, waiting on (read-only)",
                         epilog=br_epilog)
    s.add_argument("--root", action="append", help="repository, or folder of repositories (repeatable; default: "
                                                   "delivery.branches.roots, else this project's repository)")
    s.add_argument("--limit", type=int, default=20, help="requirements printed (default: %(default)s)")
    s = brsub.add_parser("plan", help="sort branches and worktrees into cleanable, review and keep; removes nothing",
                         epilog=br_epilog)
    s.add_argument("--root", action="append", help="as for `overview`")
    _br_exclude(s)
    s.add_argument("--count-only", action="append", metavar="REPO-GLOB", help="only count this repository (repeatable)")
    s.add_argument("--idle-days", type=float, default=branches_mod.IDLE_DAYS,
                   help="a branch or worktree touched within this many days is kept (default: %(default)s)")
    s.add_argument("--no-sizes", action="store_true", help="skip measuring the space to be freed")
    s.add_argument("--limit", type=int, default=20, help="cleanable items printed (default: %(default)s)")
    s.add_argument("--out", metavar="DIR", help="write the whole plan to DIR/plan.json and a readable list to DIR/清单.md")
    s = brsub.add_parser("clean", help="preview a plan; with --apply PLAN-ID remove what still passes every check",
                         epilog=br_epilog)
    s.add_argument("--plan", required=True, metavar="FILE", help="plan.json written by `branches plan --out`")
    s.add_argument("--apply", metavar="PLAN-ID", help="ask the owner to confirm this plan (exit 1, error.hitl); once answered, remove")
    _br_exclude(s)
    s = brsub.add_parser("restore", help="bring back what a cleanup removed; overwrites nothing", epilog=br_epilog)
    s.add_argument("record_id", help="record_id printed by `branches clean --apply`")
    s.add_argument("--branch", action="append", help="only this branch (repeatable)")
    s = brsub.add_parser(
        "push", help="ordinary push of HEAD to a shared branch the owner listed; refuses everything else",
        epilog="Never forces, creates a branch, or pushes a main, release or production branch. The owner's list is "
               "`push_branches` in ~/.loome/config/loome.json. Exit codes: 0 pushed or up to date, 1 refused or failed "
               "(error.code: refused, behind, untested, state), 2 usage.")
    s.add_argument("--repo", help="checkout whose HEAD is pushed (default: current directory)")
    s.add_argument("--remote", default="origin", help="remote name (default: %(default)s)")
    s.add_argument("--branch", required=True, help="exact branch name on the remote")
    s.add_argument("--run", action="append", metavar="TESTRUN",
                   help="testrun alias that passed on this commit, from `test run` (repeatable, needed to push)")
    s.add_argument("--dry-run", action="store_true", help="run every check and list the commits, without pushing")
    s = brsub.add_parser(
        "reconcile",
        help="classify ready runs (ghost, merged, cancelled, undecided) and optionally archive settled ones",
    )
    s.add_argument("--apply", action="store_true", help="archive settled ready runs (default: dry-run preview)")
    s = brsub.add_parser(
        "sync",
        help="safely fast-forward local default branches for registered or explicit repos",
    )
    s.add_argument("--repo", action="append", metavar="PATH", help="repository path to sync (repeatable)")
    s.add_argument("--check-only", action="store_true", help="report behind/ahead without modifying local branches")

    wtp = sub.add_parser("worktree", help="bind worktrees to work items and adopt manual external-agent tasks")
    wtsub = wtp.add_subparsers(dest="wtcmd", required=True)
    s = wtsub.add_parser("adopt", help="adopt an existing git worktree from any agent into loome tracking")
    s.add_argument("--path", required=True, help="worktree directory path")
    s.add_argument("--work-item", help="existing work_item ref to link")
    s.add_argument("--title", help="title for a new work_item when no ref is given")
    s.add_argument("--session", help="external agent session id")
    s.add_argument("--host", help="external host/agent identifier")
    s = wtsub.add_parser("bind", help="bind a git worktree to a work_item ref")
    s.add_argument("--path", required=True, help="worktree directory path")
    s.add_argument("--work-item", help="work_item ref")
    s.add_argument("--session", help="session id")
    s.add_argument("--host", help="host identifier")
    s.add_argument("--title", help="optional display title")
    s = wtsub.add_parser("list-unbound", help="list git worktrees not bound to any loome issue, run, or stop record")
    s.add_argument("--root", action="append", help="repository or folder of repositories (repeatable)")
    s.add_argument("--include-main", action="store_true", help="also include main checkouts")
    wtsub.add_parser("list", help="list all bound worktrees")
    s = wtsub.add_parser("ensure", help="create or reuse a single work_item-bound worktree")
    s.add_argument("--work-item", required=True, help="work_item ref")
    s.add_argument("--repo", required=True, help="target git repository path")
    s.add_argument("--branch", help="branch name (default: feat/<slug(work_item)>)")
    s.add_argument("--base", help="base ref/commit (default: origin/HEAD, main, master, or HEAD)")
    s.add_argument("--root", help="worktrees root directory (default: <repo.parent>/<repo.name>-worktrees)")
    s.add_argument("--session", help="session id")
    s.add_argument("--host", help="host identifier")
    s.add_argument("--title", help="optional display title")
    s = wtsub.add_parser("unbind", help="remove a worktree binding from tracking")
    s.add_argument("--path", required=True, help="worktree directory path")
    s = wtsub.add_parser("gc", help="reclaim settled/stale worktrees and strip old build artifacts")
    gcmode = s.add_mutually_exclusive_group()
    gcmode.add_argument("--apply", action="store_true", help="apply reclamation and trash stale items")
    gcmode.add_argument("--dry-run", action="store_true", help="preview actions without mutating (default)")
    s.add_argument("--root", action="append", help="additional worktree root directory to scan (repeatable)")
    s.add_argument("--stale-days", type=float, help="idle days before reclaiming stale worktrees (default: 21)")
    s.add_argument("--artifact-days", type=float, help="idle days before stripping node_modules/dist (default: 7)")

    dlvp = sub.add_parser("delivery", help="delivery runtime drift inspection (read-only)")
    dlvsub = dlvp.add_subparsers(dest="dlvcmd", required=True)
    s = dlvsub.add_parser(
        "audit",
        help="read-only Desired-vs-Observed drift audit across runs, H4 answers, bindings, and external worktrees",
        epilog="Exit codes: 0 ok (read-only; no state modified), 1 audit error, 2 usage.",
    )
    s.add_argument("--state-root", help="override state root (default: resolved LOOME_STATE_ROOT / install)")
    s.add_argument("--root", action="append", help="additional worktree root directory to scan (repeatable)")
    s.add_argument("--format", choices=("json", "text"), default="json", help="output format (default: json)")
    s.add_argument("--limit", type=int, default=delivery_audit_mod.DEFAULT_LIMIT,
                   help=f"max records per section (default: {delivery_audit_mod.DEFAULT_LIMIT})")
    s.add_argument("--all", action="store_true", help="include all records without truncation")
    s.add_argument("--stale-behind", type=int, default=delivery_audit_mod.DEFAULT_STALE_BEHIND,
                   help=f"commits-behind threshold for stale owner review (default: {delivery_audit_mod.DEFAULT_STALE_BEHIND})")

    s = sub.add_parser(
        "self-apply",
        help="apply a finished branch of loome's own repository: check, independent review, merge, push main, reinstall",
        epilog="Works only on the source checkout this install was made from. Can take up to an hour: run it in the "
               "background. Exit codes: 0 applied, 1 not applied or not finished (error.code), 2 usage.",
    )
    s.add_argument("branch", help="local branch with everything committed")
    s.add_argument("--origin", choices=self_apply_mod.ORIGINS, default="accepted",
                   help="branch origin: 'accepted' (default) or 'self-proposed' (blocks SAFETY_PATHS/graders)")

    ev = sub.add_parser("evolve", help="self-upgrading harness engine (evidence, proposals, brief, approve/reject/rollback)")
    evsub = ev.add_subparsers(dest="evcmd", required=True)
    s = evsub.add_parser("collect", help="build a read-only evidence bundle from runs, denials, checks and bench")
    s.add_argument("--out", help="optional output directory (default: <state-root>/evolve/evidence/<ts>)")
    s.add_argument("--limit", type=int, default=20, help="max entries per evidence source")
    s = evsub.add_parser("propose", help="collect evidence and emit a proposer brief filtering suppressed fingerprints")
    s.add_argument("--out", help="optional output directory")
    s.add_argument("--limit", type=int, default=20, help="max entries per evidence source")
    s = evsub.add_parser("record", help="record a self-upgrade proposal/trial into results.tsv and brief.json")
    s.add_argument("--payload", help="JSON payload, '-' for stdin, or @file (overrides individual flags)")
    s.add_argument("--title", help="proposal title")
    s.add_argument("--lens", choices=evolve_mod.LENSES, default="failure_miner")
    s.add_argument("--tier", choices=evolve_mod.RISK_TIERS, default="tier2_review")
    s.add_argument("--evidence", default="", help="short trigger evidence summary")
    s.add_argument("--files", action="append", default=[], help="changed file path (repeatable)")
    s.add_argument("--safety-paths", action="append", default=[], help="explicit safety path (repeatable)")
    s.add_argument("--fingerprint", help="stable proposal fingerprint")
    s.add_argument("--branch", help="staged branch name")
    s.add_argument("--rollback-ref", help="refs/loome/rollback/... ref if already applied")
    s.add_argument("--status", choices=evolve_mod.PROPOSAL_STATUSES, help="explicit proposal status")
    s.add_argument("--check-pass", action="store_true", help="dev/check.sh passed")
    s.add_argument("--bench-screen-delta", type=float, default=0.0)
    s.add_argument("--bench-heldout-delta", type=float, default=0.0)
    s.add_argument("--interruptions-delta", type=float, default=0.0)
    s.add_argument("--context-budget-delta", type=int, default=0)
    s.add_argument("--review-clean", action="store_true", help="independent review passed")
    s.add_argument("--no-hitl", action="store_true", help="do not open a linked HITL item")
    s = evsub.add_parser("brief", help="print the capped (max 5 ranked) Morning Review Brief JSON")
    s.add_argument("--limit", type=int, default=evolve_mod.BRIEF_CAP)
    s = evsub.add_parser("approve", help="approve a pending proposal and close its linked HITL item")
    s.add_argument("id", help="proposal ID (EV-...)")
    s.add_argument("--by", required=True, help="approver identity")
    s = evsub.add_parser("reject", help="reject a proposal, suppress its fingerprint, and close its linked HITL item")
    s.add_argument("id", help="proposal ID (EV-...)")
    s.add_argument("--by", required=True, help="reviewer identity")
    s.add_argument("--suppress-days", type=int, default=evolve_mod.DEFAULT_SUPPRESS_DAYS)
    s.add_argument("--reason", default="", help="rejection reason")
    s = evsub.add_parser("rollback", help="roll back a refs/loome/rollback/... ref or proposal ID")
    s.add_argument("ref", help="rollback ref or proposal ID")
    s.add_argument("--by", required=True, help="actor identity")
    s.add_argument("--push", action="store_true", help="push revert commit if main was already pushed")
    evsub.add_parser("status", help="compact self-upgrade status summary")

    mt = sub.add_parser("model-tiers", help="vendor-neutral model tier registry (s/m/l/xl + effort)")
    mtsub = mt.add_subparsers(dest="mtcmd", required=True)
    s = mtsub.add_parser("show", help="show effective model-tier mappings (default < auto < pinned)")
    s.add_argument("--host", help="host adapter name (default: all discovered hosts)")
    s = mtsub.add_parser("resolve", help="resolve <tier>[:<effort>] for a host")
    s.add_argument("--host", required=True, help="host adapter name")
    s.add_argument("--spec", required=True, help="abstract tier spec, e.g. s:low, m:medium, l:high")
    s = mtsub.add_parser("pin", help="pin a host tier in the user layer (skipped by auto-refresh)")
    s.add_argument("--host", required=True, help="host adapter name")
    s.add_argument("--tier", required=True, help="tier name: s, m, l, or xl")
    s.add_argument("--model", required=True, help="concrete model ID to pin")
    s.add_argument("--effort", choices=model_tiers_mod.EFFORTS, help="default effort for this pinned tier")
    s.add_argument("--reason", default="", help="why this tier is pinned")
    s = mtsub.add_parser("unpin", help="remove a user pin for a host tier")
    s.add_argument("--host", required=True, help="host adapter name")
    s.add_argument("--tier", required=True, help="tier name: s, m, l, or xl")
    s = mtsub.add_parser("refresh", help="apply a verified auto-refresh update (skips user-pinned tiers)")
    s.add_argument("--host", required=True, help="host adapter name")
    s.add_argument("--payload", required=True, help="JSON object of tier updates, '-' for stdin, or @file")
    s.add_argument("--available", action="append", default=None, help="available model ID from local CLI probe (repeatable)")
    s.add_argument("--preflight", action="store_true", help="run runner smoke preflight on each candidate model")
    s.add_argument("--source", action="append", default=[], help="evidence source (repeatable)")
    s.add_argument("--reason", default="", help="summary of why this refresh ran")
    s = mtsub.add_parser("rollback", help="roll back the auto-refresh layer for a host")
    s.add_argument("--host", required=True, help="host adapter name")
    s.add_argument("--id", help="history entry ID to roll back to before it (default: latest)")
    s = mtsub.add_parser("history", help="list auto-refresh and rollback history")
    s.add_argument("--host", help="filter by host adapter name")
    s.add_argument("--limit", type=int, default=20, help="maximum entries to return")

    for name in pure.COMMANDS:
        s = sub.add_parser(name, help="pure helper; JSON payload on stdin or --payload")
        s.add_argument("--payload", help="JSON, '-' for stdin (default), or @file")
    return p


def build_decisions_promote_parser() -> argparse.ArgumentParser:
    p = Parser(
        prog="delivery decisions promote",
        description="Preview (default) or execute (--confirm) post-merge promotion of iteration decisions to online.",
    )
    p.add_argument("--config", help="project config (default: <repo>/.loome/config/project.json)")
    p.add_argument("--db", help="data store path, passed to `loome data --db`")
    p.add_argument("--work-item", required=True, help="work_item ref whose prototype/dev decisions are promoted")
    p.add_argument("--release", help="optional release ref to link promoted online decisions via ships_in")
    p.add_argument("--target-branch", default=decision_promote.DEFAULT_TARGET_BRANCH,
                   help=f"target online branch or release tag (default: {decision_promote.DEFAULT_TARGET_BRANCH})")
    p.add_argument("--repo-root", action="append", metavar="REPO=PATH",
                   help="local git checkout path for branch merge ancestry verification (repeatable)")
    p.add_argument("--confirm", action="store_true",
                   help="create online decisions, add promotes/ships_in links, and run checks.sync()")
    p.set_defaults(cmd="decisions_promote")
    return p


def read_payload(value):
    text = sys.stdin.read() if value in (None, "-") else (
        Path(value[1:]).read_text(encoding="utf-8") if value.startswith("@") else value)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise work_items.WorkItemError(f"payload is not valid JSON: {exc}", "usage")


def _check_gate_pre_release(db: data_mod.Data, evidence_path: str, phase: str, *,
                            work_item: str | None = None) -> tuple[dict | None, list[str]]:
    """Evaluate pre-release gates during `gate check` and mirror blocks/warnings to stderr."""
    try:
        return gates.evaluate_pre_release_gate(db, evidence_path, phase, work_item=work_item)
    except gates.GateError as exc:
        sys.stderr.write(str(exc) + "\n")
        for w in exc.extra.get("warnings") or []:
            sys.stderr.write(w + "\n")
        raise


def advance(conf, db, a):
    store = db.get(a.work_item)
    if store["kind"] != "work_item":
        raise work_items.WorkItemError(f"{a.work_item} is a {store['kind']}, not a work_item", "usage")
    d = store["data"]
    if d.get("status") == "cancelled":
        raise work_items.WorkItemError(f"{data_mod.label(store)} is cancelled", "state")
    current = d.get("phase", "selected")
    gates.next_state(current, a.phase, a.rework_reason)
    rework = a.phase == "implementing" and gates.PHASES.index(current) > gates.PHASES.index("implementing")
    message = None
    pre_release = None
    pre_warns: list[str] = []
    if not rework:
        if not a.evidence:
            raise work_items.WorkItemError("--evidence is required to advance", "usage")
        evidence = gates.read_evidence(a.evidence)
        rid = evidence.get("requirement_id")
        if rid not in set(d.get("legacy", [])) | {store["id"], store["alias"]}:
            raise work_items.WorkItemError(f"{a.evidence} is for requirement {rid!r}, not {data_mod.label(store)} "
                                           f"(legacy {d.get('legacy', [])})", "invalid")
        ok, message, _ = gates.check(a.evidence, a.phase, d.get("type") or d.get("work_type"),
                                     lambda _rid: acceptance.of_work_item(conf.delivery.get("policies") or {}, db, store),
                                     runs=testing.RunLookup(db, conf), here=a.root)
        if not ok:
            raise gates.GateError("gate", message)
        if a.phase == "selected":  # the prototype handoff (docs/prototype-flow.md)
            if not d.get("acceptance"):
                raise gates.GateError("gate", f"BLOCK selected: {data_mod.label(store)} has no acceptance "
                                              f"criteria (its `acceptance` list); they bind engineering")
            proto_tech = db.q(kind="decision", linked=store["id"], type="technical", stage="prototype")
            for rec in proto_tech:
                rd = rec["data"]
                if rd.get("status") == "decided":
                    raise gates.GateError(
                        "gate",
                        f"BLOCK selected: technical decision {data_mod.label(rec)} was marked decided "
                        "during prototype; technical decisions must stay proposed until engineering handoff",
                    )
                if rd.get("status") != "rejected" and rd.get("chosen") and not rd.get("skip_reason"):
                    cands = rd.get("candidates")
                    if not isinstance(cands, list) or len(cands) < 2:
                        raise gates.GateError(
                            "gate",
                            f"BLOCK selected: autonomous technical choice {data_mod.label(rec)} must "
                            "record at least two compared candidates (or skip_reason) so engineering can switch",
                        )
        from_prototype = a.phase == "selected" or any(
            h.get("phase") == "selected" for h in d.get("phase_history", []))
        open_type = {"selected": "product", "planned": "technical"}.get(a.phase)
        if open_type and from_prototype:
            still_open = db.q(kind="decision", linked=store["id"], type=open_type, status="proposed")
            if open_type == "technical":
                unresolved = []
                for rec in still_open:
                    promoted_by = rec.get("promoted_by") or []
                    if any(db.get(p["alias"])["data"].get("status") == "decided"
                           for p in promoted_by if p.get("alias")):
                        continue
                    unresolved.append(rec)
                still_open = unresolved
            if still_open:
                names = ", ".join(data_mod.label(r) for r in still_open)
                raise gates.GateError("gate", f"BLOCK {a.phase}: {open_type} decisions linked to "
                                              f"{data_mod.label(store)} are still proposed: {names}")
        if a.phase in gates.PRE_RELEASE_PHASES:
            pre_release = work_items.collect_pre_release_items(db, store)
            block_msg, pre_warns = gates.check_pre_release(a.phase, pre_release)
            if block_msg:
                full_block = f"BLOCK {a.phase}: {block_msg}"
                sys.stderr.write(full_block + "\n")
                for w in pre_warns:
                    sys.stderr.write(w + "\n")
                extra = {"pre_release": pre_release, **({"warnings": pre_warns} if pre_warns else {})}
                raise gates.GateError("gate", full_block, extra=extra)
            if a.phase in gates.PRE_RELEASE_BLOCK_PHASES:
                try:
                    _, rc_warns = gates.evaluate_release_checks_gate(
                        a.evidence, a.phase, checks_path=getattr(a, "checks", None), db=db,
                    )
                except gates.GateError as exc:
                    merged_warns = [*pre_warns]
                    for w in exc.extra.get("warnings") or []:
                        if w not in merged_warns:
                            merged_warns.append(w)
                    sys.stderr.write(f"{exc}\n")
                    for w in merged_warns:
                        sys.stderr.write(w + "\n")
                    extra = dict(exc.extra)
                    if merged_warns:
                        extra["warnings"] = merged_warns
                    raise gates.GateError(exc.code, str(exc), extra=extra) from exc
                pre_warns.extend(rc_warns)
            for w in pre_warns:
                sys.stderr.write(w + "\n")
    status, stage = gates.STATUS[a.phase]
    entry = {"phase": a.phase, "at": work_items.now(), "by": a.by}
    if a.evidence:
        entry["evidence"] = work_items.portable(Path(a.evidence), conf.root)
    if rework:
        entry["rework_reason"] = a.rework_reason
    changes = {"phase": a.phase, "status": status, "verifying_stage": stage,
               "phase_history": list(d.get("phase_history", [])) + [entry]}
    if a.phase == "released" and not d.get("released_at"):
        changes["released_at"] = entry["at"]
    out = db.update(store["id"], changes, expect_rev=store["rev"])
    rec = out["record"]
    res = {**data_mod.numbers(rec), "id": rec["id"], "alias": rec["alias"], "phase": a.phase,
           "status": status, "verifying_stage": stage, "check": message}
    if pre_warns:
        res["notes"] = pre_warns
    if pre_release and (pre_release["hard"] or pre_release["soft"] or pre_release.get("completion")):
        res["pre_release"] = pre_release
    ev_name = f"work_item.{a.phase}"
    sr = cfg.state_root()
    if sr is not None and ev_name in callbacks_mod.EVENTS:
        full_rec = db.get(rec["id"])
        adv_ctx = {"phase": a.phase, "by": a.by}
        if entry.get("evidence"):
            adv_ctx["evidence"] = entry["evidence"]
        cb_res = callbacks_mod.emit_event(conf, db, sr, ev_name, work_item=full_rec, parent_rec=full_rec, context=adv_ctx)
        if cb_res.get("fired"):
            res["callbacks"] = cb_res["fired"]
    return res, pre_warns


def checkout(a) -> Path:
    if getattr(a, "root", None):
        return Path(a.root).expanduser()
    top = cfg.git_toplevel(Path.cwd())
    if top is None:
        raise testing.TestsError("not in a git checkout; pass --root", "usage")
    return top


def test_command(conf, db, a):
    if a.tcmd == "policy":
        return testing.policy(conf, a.repo, a.trigger)
    if a.tcmd == "trigger":
        return testing.trigger_setup(conf, a.repo, a.mode, repo_dir=a.repo_dir)
    if a.tcmd == "status":
        return testing.status(conf, db, a.item, a.repo, checkout(a) if a.repo else None)
    if a.tcmd == "record":
        counts = {k: getattr(a, k) for k in testing.COUNT_KEYS if getattr(a, k) is not None}
        data = {"repo": a.repo, "mode": a.mode, "items": [], "command": a.command, "outcome": a.outcome,
                "expect": a.expect, "counts": counts, "commit": a.commit, "exit_code": None,
                "source": "recorded"}  # made elsewhere: the `tests` gate takes it only under an exception
        if a.log:
            data["log"] = a.log
        try:
            data["root"] = str(checkout(a))  # where the commit is looked up when the gate compares it
        except testing.TestsError:
            pass
        if a.commit and data.get("root"):
            data["commit"] = testing.resolve_commit(Path(data["root"]), a.commit)
        return testing.record(conf, db, data, verifies=a.verifies, by=a.by, transcript=a.transcript,
                              trigger=a.trigger, env=a.env)
    sel = testing.select(conf, db, a.repo, checkout(a), a.item, a.diff, a.full)
    if a.tcmd == "select":
        return sel
    verifies = a.verifies or ([a.item] if a.item else [])
    if not verifies:
        raise testing.TestsError("--for <item> is required with --diff or --full", "usage")
    log_dir = conf.workdir / "test-runs" if conf.workdir else None
    out = testing.run(conf, db, sel, verifies=verifies, expect=a.expect, by=a.by,
                      transcript=a.transcript, trigger=a.trigger, timeout=a.timeout, log_dir=log_dir)
    out["selection"] = {k: sel.get(k) for k in ("mode", "items", "item_names", "base", "reasons", "sel_reasons",
                                                "unmapped", "quarantined", "risk_tags_hit", "full_reason")
                        if sel.get(k)}
    if sel.get("mode") == "diff" and "risk_omitted" in sel:
        out["selection"]["risk_omitted"] = sel["risk_omitted"]
    return out


def open_intake_hitl(sr) -> dict[str, tuple]:
    """Id -> `work_items.hitl_key` of the open HITL items about a work_item (`current` in the decide view)."""
    if sr is None:
        return {}
    try:
        items = hitl_items.list_items(sr, status="open")
    except hitl_items.HitlError:
        return {}
    return {h["id"]: work_items.hitl_key(h) for h in items
            if (h.get("origin") or {}).get("kind") == "record"
            and (h.get("origin") or {}).get("record_kind") == "work_item"}


def hitl_answer_telemetry_cluster(a, conf, db, sr, ctx, *, extra_meta: dict | None = None) -> dict:
    """`hitl answer` on a telemetry_cluster proposal: close the HITL item and promote or dismiss signals."""
    item = hitl_items.get(sr, a.item_id)
    origin = item.get("origin") or {}
    if a.choice not in ("accept", "decline"):
        raise work_items.WorkItemError(
            f"{a.choice!r} is not a valid telemetry proposal choice; expected: accept, decline", "usage"
        )
    if a.priority and a.priority not in work_items.PRIORITIES:
        raise work_items.WorkItemError(f"invalid priority {a.priority!r}", "usage")
    telemetry_triage_mod.validate_proposal_origin(origin)
    rules_path = Path(a.rules) if getattr(a, "rules", None) else conf.rules_path
    rules = _load_effective_rules(rules_path)
    q = work_items.WorkItems(db, conf.project, rules, delivery_cfg=conf.delivery)
    tt_cfg = telemetry_triage_mod.effective_config(autopilot_config.load(sr))
    was_open = item.get("status") == "open"
    if was_open:
        eff_priority = (a.priority or tt_cfg["priority"]) if a.choice == "accept" else a.priority
        meta = {"priority": eff_priority, "reason": a.reason or a.text, **(extra_meta or {})}
    else:
        meta = item.get("answer_meta")
        if meta is not None and ((a.priority and a.priority != meta.get("priority"))
                                 or (a.reason and a.reason != meta.get("reason"))):
            raise work_items.WorkItemError(
                f"{a.item_id} was already answered with a different priority or reason "
                f"(priority {meta.get('priority')!r}, reason {meta.get('reason')!r})", "usage"
            )
    answered = hitl_items.answer(
        sr, a.item_id, a.choice, text=a.text, by=a.by, confirmed=a.confirm, meta=meta, **ctx
    )
    if not was_open:
        return {**answered, "telemetry_cluster": None, "warnings": []}
    applied = telemetry_triage_mod.apply_proposal_answer(
        q,
        origin,
        a.choice,
        by=a.by,
        text=a.reason or a.text,
        priority=a.priority,
        config=tt_cfg,
        body=item.get("body"),
    )
    if applied.get("promoted_id") and applied.get("auto_start"):
        wake_files.drop(sr, f"intake-{applied['promoted_id']}")
    warnings: list[str] = []
    if applied.get("promoted_id") or applied.get("archived_ids"):
        try:
            warnings.extend(work_item_sync.after_write(a.db))
        except Exception:  # noqa: BLE001 - a sync problem never undoes the decision
            pass
    return {**answered, "telemetry_cluster": applied, "warnings": warnings}


def hitl_answer_intake(a, conf, db, sr, ctx, *, extra_meta: dict | None = None) -> dict:
    """`hitl answer` on a work_item: validate the application, close the HITL item, then apply it."""
    item = hitl_items.get(sr, a.item_id)
    origin = item.get("origin") or {}
    if a.choice not in work_items.DECISIONS:
        raise work_items.WorkItemError(f"{a.choice!r} is not a decision; expected: {', '.join(work_items.DECISIONS)}", "usage")
    rules_path = Path(a.rules) if getattr(a, "rules", None) else conf.rules_path
    rules = _load_effective_rules(rules_path)
    q = work_items.WorkItems(db, conf.project, rules, delivery_cfg=conf.delivery)
    was_open = item.get("status") == "open"
    apply_args = SimpleNamespace(id=origin["ref"], by=a.by, decision=a.choice, priority=a.priority,
                                 reason=a.reason or a.text, expect_basis=origin.get("basis"),
                                 expect_prep_hash=origin.get("prep_hash"), dry_run=True)
    if was_open:
        eff = q.prep_apply(apply_args)["effective"]
        meta = {"priority": eff["priority"], "reason": eff["reason"], **(extra_meta or {})}
    else:
        meta = item.get("answer_meta")
        if meta is not None and ((a.priority and a.priority != meta.get("priority"))
                                 or (a.reason and a.reason != meta.get("reason"))):
            raise work_items.WorkItemError(
                f"{a.item_id} was already answered with a different priority or reason "
                f"(priority {meta.get('priority')!r}, reason {meta.get('reason')!r})", "usage")
    answered = hitl_items.answer(sr, a.item_id, a.choice, text=a.text, by=a.by, confirmed=a.confirm,
                                 meta=meta, **ctx)
    if not was_open:
        cur, _ = q.load(origin["ref"])
        if not (work_items.prep_state(cur) == "fresh" and cur["prep"].get("basis") == origin.get("basis")
                and (origin.get("prep_hash") is None or work_items.prep_hash(cur["prep"]) == origin["prep_hash"])
                and not work_items.decided_after_prep(cur)):
            return {**answered, "work_item": None, "warnings": []}
    if meta is not None:
        apply_args.priority, apply_args.reason = meta.get("priority"), meta.get("reason")
    apply_args.dry_run = False
    applied = q.prep_apply(apply_args)
    warnings = []
    try:
        emit_intake_callbacks(conf, db, sr, q, applied)
    except Exception as exc:  # noqa: BLE001 - a callback problem never undoes the decision
        warnings.append(f"callbacks not emitted: {exc}")
    try:
        warnings.extend(work_item_sync.after_write(a.db))
    except Exception:  # noqa: BLE001 - a sync problem never undoes the decision
        pass
    return {**answered, "work_item": applied, "warnings": warnings}


def emit_intake_callbacks(conf, db, sr, q, res: dict) -> None:
    """Fire the `work_item.<status>` callback after a prep-apply that took a decision (adds `res["callbacks"]`)."""
    if sr is None or not any(s.startswith("decision ") for s in res["applied"]):
        return
    ev_name = f"work_item.{res['status']}"
    if ev_name in callbacks_mod.EVENTS:
        item, _ = q.load(res["id"])
        cb_res = callbacks_mod.emit_event(conf, db, sr, ev_name, work_item=item)
        if cb_res.get("fired"):
            res["callbacks"] = cb_res["fired"]


def _maybe_drop_prep_wake(sr, q, item_id: str | None) -> None:
    """Drop an `intake-prep-<id>` wake file when `item_id` is an eligible unprepped/stale work item."""
    if sr is None or not item_id:
        return
    try:
        if q.prep_eligible(item_id):
            wake_files.drop(sr, f"intake-prep-{item_id}")
    except Exception:  # noqa: BLE001 - best effort wake
        pass


def _emit_collected_intake_events(
    conf,
    db,
    sr,
    q,
    entries: list[dict],
    warnings: list[str] | None = None,
) -> None:
    """Emit creation/acceptance callbacks and wake files for newly collected work items."""
    for entry in entries:
        if entry.get("duplicate_ref"):
            if entry.get("reopened"):
                _maybe_drop_prep_wake(sr, q, entry.get("id"))
            continue
        if sr is not None:
            try:
                item, _ = q.load(entry["id"])
                fired: list[dict] = []
                fired.extend(callbacks_mod.emit_event(conf, db, sr, "work_item.created", work_item=item).get("fired") or [])
                if entry.get("status") == "ready":
                    fired.extend(callbacks_mod.emit_event(conf, db, sr, "work_item.ready", work_item=item).get("fired") or [])
                if fired:
                    entry["callbacks"] = fired
            except Exception as exc:  # noqa: BLE001 - a callback issue never fails committed items
                if warnings is not None:
                    warnings.append(f"callbacks not emitted for {entry.get('id')}: {type(exc).__name__}: {exc}")
        if entry.get("status") == "ready" or (entry.get("rule_match") or {}).get("auto_start"):
            wake_files.drop(sr, f"intake-{entry.get('id')}")
        _maybe_drop_prep_wake(sr, q, entry.get("id"))


def _close_reconciled_hitl(
    sr,
    reconciled_items: list[dict],
    warnings: list[str] | None = None,
) -> list[dict]:
    """Close open HITL decision cards linked to work items archived by remote reconciliation."""
    if sr is None or not reconciled_items:
        return []
    reasons_by_key: dict[str, str] = {}
    for entry in reconciled_items:
        if not isinstance(entry, dict):
            continue
        reason_code = str(entry.get("reason_code") or "remote_closed").strip() or "remote_closed"
        for k in (entry.get("id"), entry.get("alias"), entry.get("number")):
            if isinstance(k, str) and k.strip():
                reasons_by_key[k.strip()] = reason_code
    if not reasons_by_key:
        return []
    try:
        open_items = hitl_items.list_items(sr, status="open")
    except hitl_items.HitlError as exc:
        if warnings is not None:
            warnings.append(f"reconcile HITL cleanup skipped: {exc}")
        return []
    closed: list[dict] = []
    for h in open_items:
        origin = h.get("origin") or {}
        if origin.get("kind") != "record" or origin.get("record_kind") != "work_item":
            continue
        rec_id = str(
            origin.get("ref")
            or origin.get("record_id")
            or origin.get("id")
            or (h.get("binding") or {}).get("work_item_id")
            or ""
        ).strip()
        if rec_id not in reasons_by_key:
            continue
        reason = f"reconciled:{reasons_by_key[rec_id]}"
        try:
            hitl_items.close_item(sr, h["id"], reason=reason, by="collector")
            closed.append({"id": h["id"], "work_item_id": rec_id, "reason": reason})
        except Exception as exc:  # noqa: BLE001 - best-effort cleanup
            if warnings is not None:
                warnings.append(f"reconcile HITL close failed for {h.get('id')}: {exc}")
    return closed


def resolve_repo(root: Path, name: str) -> Path | None:
    """The local checkout of a logical repo: from the project's registry, else next to the project."""
    repo_name, _branch = parse_repo_ref(name)
    if not repo_name:
        return None
    sys.path.insert(0, str(LOOME_ROOT / "install"))
    try:
        from loome_install import repos as repos_mod
        rels = [rel for _u, rel, _off, _clone in repos_mod.registry_entries(root)]
    except Exception:  # noqa: BLE001 - no registry: fall back to a sibling checkout
        rels = []
    finally:
        sys.path.pop(0)
    for rel in rels:
        if Path(rel).name == repo_name and (root / rel).is_dir():
            return (root / rel).resolve()
    sibling = root.parent / repo_name
    return sibling.resolve() if sibling.is_dir() else None


def project_repos(root: Path, delivery_cfg: dict | None = None) -> list[dict]:
    """List business repositories registered in the project, with local availability."""
    sys.path.insert(0, str(LOOME_ROOT / "install"))
    try:
        from loome_install import repos as repos_mod
        entries = repos_mod.registry_entries(root)
    except Exception:  # noqa: BLE001 - unreadable registry degrades gracefully
        entries = []
    finally:
        sys.path.pop(0)
    seen: set[str] = set()
    root_resolved = root.resolve()
    out: list[dict] = []
    for url, rel, _rules_off, clone_off in entries:
        name = Path(rel).name
        if clone_off:
            if name:
                seen.add(name)
            continue
        if not name or name in seen:
            continue
        local = resolve_repo(root, name)
        if local is not None and local.resolve() == root_resolved:
            continue
        seen.add(name)
        out.append({"name": name, "rel": rel, "url": url, "available": local is not None})
    if not entries and isinstance(delivery_cfg, dict):
        repo_cfg = delivery_cfg.get("repositories")
        if isinstance(repo_cfg, dict):
            for name in repo_cfg:
                if not isinstance(name, str) or not name or name in seen:
                    continue
                local = resolve_repo(root, name)
                if local is None or local.resolve() == root_resolved:
                    continue
                seen.add(name)
                out.append({"name": name, "rel": None, "url": None, "available": True})
    return out


TICK_STALE_S = 24 * 3600  # an autopilot that has not ticked for a day holds no bug back


def repro_cannot(conf, sr):
    """item -> why the autopilot of this machine will not reproduce a bug (a code), None when it will."""
    off = None
    try:
        settings = autopilot_config.load(sr) if sr is not None else {}
        if not settings.get("enabled") or not slot_sizing.is_enabled("background", settings):
            off = "autopilot_off"
        elif not autopilot_mod.ticked_within(sr, TICK_STALE_S):
            off = "autopilot_stopped"
        elif not autopilot_mod.attempts_readable(sr):
            off = "attempts_unreadable"
    except (autopilot_config.AutopilotConfigError, KeyError, TypeError, ValueError):  # the tick cannot run on it either
        off = "autopilot_off"

    def why(item: dict) -> str | None:
        if off:
            return off
        if conf is not None:
            repos = item.get("repos") or []
            if any(not parse_repo_ref(r)[0] or resolve_repo(conf.root, r) is None for r in repos):
                return "repo_not_resolvable"
        return None
    return why


def _outlet_took(sr, item_id: str) -> bool:
    """Whether an outlet took the item. The built-in local receipt is always written; it only counts when
    it is the only outlet configured."""
    outlets = hitl_items.configured_outlets(hitl_items.load_config(sr))
    sent = hitl_items.get(sr, item_id).get("sent") or {}
    return bool(set(sent) - ({hitl_items.LOCAL_OUTLET} if len(outlets) > 1 else set()))


def intake_push(conf, q, sr, a, *, now_dt=None, loome_root=None) -> dict:
    """Put every item waiting for the owner's decision into the HITL queue (`intake push`).

    Each pending item (`--view decide`) has exactly one open HITL item (origin record/intake with the
    prep basis): kept while it still matches (`intake.question_key`), otherwise the old one is closed
    (superseded) and a new one opened. A bug the autopilot still has to reproduce is held back, and its
    open question is superseded (D-52037868). Every run also opens one overview item that lists all
    pending items and names the bugs declined as not reproducible since the last one, and flushes
    the queue so everything goes out together. The overview closes once every configured outlet took it,
    at once when the policy holds or drops it; otherwise a later flush retries it. Outlets, G1 to G4 and the owner route
    are the HITL loop's (core/handoff/hitl.py); `now_dt` is injectable for tests.
    """
    work_items.processor_config(conf.delivery.get("intake_processor"))  # a bad config is a usage error
    now_dt = now_dt or dt.datetime.now(dt.timezone.utc)
    out = {"pending": 0, "pushed": 0, "opened": [], "kept": [], "superseded": [], "closed": [], "overview": None,
           "flushed": [], "dry_run": bool(a.dry_run), "reason": None}
    rows = q.list(None, None, view="decide", repro_cannot=repro_cannot(conf, sr))
    held = q.held
    declined = q.list(None, None, reason_code=work_items.CANNOT_REPRODUCE)
    unannounced = [i for i in declined if not (i.get("repro_attempt") or {}).get("announced_at")]
    out["pending"] = len(rows)
    ref_keys = ("id", "alias", "number", "full_number")
    out["held"] = [{k: r[k] for k in ref_keys if k in r} for r in held]
    out["auto_declined"] = [{k: r[k] for k in ref_keys if k in r} for r in unannounced]
    if sr is None:
        if rows or unannounced:
            raise hitl_items.HitlError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
        out["reason"] = "nothing_due"
        return out
    delivery = conf.delivery
    handoff_cfg = delivery.get("handoff") if isinstance(delivery.get("handoff"), dict) else {}
    ctx = {"loome_root": loome_root or LOOME_ROOT, "handoff_cfg": handoff_cfg, "delivery_cfg": delivery}
    open_by_ref: dict[str, list[dict]] = {}
    for h in hitl_items.list_items(sr, status="open"):
        origin = h.get("origin") or {}
        if origin.get("kind") == "record" and origin.get("record_kind") == "work_item":
            open_by_ref.setdefault(origin.get("ref"), []).append(h)
    if not a.dry_run:  # an overview left open by an interrupted run is closed first
        for h in hitl_items.list_items(sr, status="open"):
            origin = h.get("origin") or {}
            if origin.get("kind") == "notice" and origin.get("record_kind") == "work_item":
                hitl_items.close_item(sr, h["id"], reason="notice", by=a.by)
    pending_ids, held_ids = {r["id"] for r in rows}, {r["id"] for r in held}
    for ref, h in [(ref, h) for ref, hs in open_by_ref.items() if ref not in pending_ids for h in hs]:
        waits = ref in held_ids
        if not a.dry_run:
            hitl_items.close_item(sr, h["id"], reason="superseded" if waits else "resolved", by=a.by)
        out["superseded" if waits else "closed"].append(h["id"])
    if not rows and not unannounced:
        out["reason"] = "nothing_due"
        return out
    plan = []
    for row in rows:
        item, _ = q.load(row["id"])
        basis = item["prep"]["basis"]
        existing = open_by_ref.get(row["id"], [])
        key = work_items.question_key(row, item["prep"])
        keep = next((h for h in existing if work_items.hitl_key(h) == key), None)
        plan.append((row, item, basis, keep, [h for h in existing if h is not keep]))
    out["items"] = [{**{k: r[k] for k in ("id", "alias", "number", "full_number") if k in r},
                     "title": r.get("title"), **r["prep"]["digest"], "decision": r["offer"]["recommended"],
                     "choices": r["offer"]["choices"], "blocked": r["offer"]["blocked"],
                     "action": "keep" if keep else ("supersede" if old else "open")}
                    for r, _i, _b, keep, old in plan]
    out["message"] = "\n".join([
        *([work_items.auto_declined_line(unannounced, len(declined))] if unannounced else []),
        *([work_items.waiting_repro_line(held)] if held else []),
        *([work_items.overview_body(rows)] if rows else [])])
    if a.dry_run:
        return out
    for row, item, basis, keep, old in plan:
        for h in old:
            hitl_items.close_item(sr, h["id"], reason="superseded", by=a.by)
            out["superseded"].append(h["id"])
        if keep:
            hid = keep["id"]
            out["kept"].append(hid)
        else:
            offer, repro = row["offer"], work_items.question_key(row, item["prep"])[-1]
            raw_qs = item["prep"].get("questions") or []
            fields = work_items.hitl_item_fields(row, item["prep"].get("summary"), raw_qs)
            ask_qs = [{"question": str(q)} for q in raw_qs if str(q).strip()] or [
                {"question": f"Triage {row.get('number') or row.get('alias') or row['id']}: {', '.join(offer['choices'])}"}
            ]
            created = hitl_items.ask_human(
                sr, work_item_id=row["id"], questions=ask_qs,
                hitl_type="triage_decision", choices=offer["choices"], recommended=offer["recommended"],
                origin={"kind": "record", "record_kind": "work_item", "ref": row["id"], "basis": basis,
                        "prep_hash": work_items.prep_hash(item["prep"]), "blocked": offer["blocked"],
                        "inputs": offer["inputs"], **({"repro": repro} if repro else {})},
                now=now_dt, **fields)
            hitl_items.notify(sr, created, **ctx)
            hid = created["id"]
            out["opened"].append(hid)
        last = item["prep"].get("pushed") or {}
        if last.get("hitl_id") == hid and last.get("basis") == basis:
            continue
        if q.mark_pushed(row["id"], by=a.by, hitl_id=hid, now_dt=now_dt):
            out["pushed"] += 1
    overview = hitl_items.post_notice(
        sr, hitl_type="triage_decision", body=out["message"],
        title=work_items.overview_title(len(rows)) if rows else work_items.declined_title(len(unannounced)),
        quick_replies=work_items.overview_quick_replies(rows), origin={"kind": "notice", "record_kind": "work_item"},
        now=now_dt)
    out["overview"] = overview["id"]
    action = hitl_items.notify(sr, overview, **ctx).get("action")
    out["flushed"] = hitl_items.flush(sr, **ctx)
    # `drop` is the owner's own policy: nothing to repeat.
    if unannounced and (action == "drop" or _outlet_took(sr, overview["id"])):  # otherwise the next push names them again
        for item in unannounced:
            q.mark_announced(item["id"], now_dt.astimezone(dt.timezone.utc).isoformat(timespec="seconds"))
    if action in ("hold", "drop"):  # never queued, so no flush would close it
        hitl_items.close_item(sr, overview["id"], reason="notice", by=a.by)
    return out


def _open_feedback_notices(sr) -> list[dict]:
    return [h for h in hitl_items.list_items(sr, status="open")
            if (h.get("origin") or {}).get("kind") == "notice" and (h.get("origin") or {}).get("record_kind") == "feedback"]


def feedback_open_notice(conf, sr, title, body, *, source="digest", now_dt=None, loome_root=None) -> dict:
    """Open one feedback notice (origin notice/feedback), send it through the HITL outlets, close it once delivered.

    Same pattern as the `intake push` overview, but a notice no outlet took (send error, `hold`) stays open
    and queued, so a later flush retries it; `delivered` says whether the owner can have it. Call under
    `feedback.notify_lock`. Only this notice and earlier undelivered digests are flushed (batching of other
    sources is left alone). An older undelivered reconcile notice is superseded by a new one (it has the same
    items and more).
    """
    delivery = conf.delivery
    handoff_cfg = delivery.get("handoff") if isinstance(delivery.get("handoff"), dict) else {}
    ctx = {"loome_root": loome_root or LOOME_ROOT, "handoff_cfg": handoff_cfg, "delivery_cfg": delivery}
    retry = set()
    for h in _open_feedback_notices(sr):
        if source == "reconcile" == (h.get("origin") or {}).get("source") or not (
                h.get("queued") and h.get("policy") in (None, "send")):
            hitl_items.close_item(sr, h["id"], reason="superseded", by="feedback")
        else:
            retry.add(h["id"])
    notice = hitl_items.post_notice(
        sr, hitl_type="triage_decision", title=title, body=body,
        origin={"kind": "notice", "record_kind": "feedback", "source": source}, now=now_dt)
    action = hitl_items.notify(sr, notice, **ctx).get("action")
    flushed = hitl_items.flush(sr, only=retry | {notice["id"]}, **ctx)
    cur = hitl_items.get(sr, notice["id"])
    delivered = _outlet_took(sr, notice["id"]) or action == "drop"  # `drop` is the owner's own policy: nothing to retry
    if delivered:
        hitl_items.close_item(sr, notice["id"], reason="notice", by="feedback")
    return {"notice": notice["id"], "delivered": delivered, "held": action == "hold",
            "errors": cur.get("send_errors") or {}, "flushed": flushed}


def feedback_notify_new(conf, sr, result, *, warnings=None, now_dt=None, loome_root=None) -> dict:
    """Notify the owner once about actionable `next_actions` items not notified before (`reconcile --notify`).

    Stages in off/observe never reach `next_actions` (PS-1); nothing is written when none are enabled.
    Read, send and save run under `feedback.notify_lock`; the notified set is saved only when an outlet took the
    notice, and does not shrink when the run had collector warnings.
    """
    out = {"notified": 0, "notice": None, "reason": None}
    if not result.get("enabled_stages"):
        out["reason"] = "no_enabled_stages"
        return out
    with feedback_mod.notify_lock(sr):
        delta = feedback_mod.notify_delta(conf, sr, result.get("next_actions") or [])
        if delta["new"]:
            sent = feedback_open_notice(conf, sr, feedback_mod.notice_title(conf, len(delta["new"])),
                                        feedback_mod.notice_body(delta), source="reconcile",
                                        now_dt=now_dt, loome_root=loome_root)
            out.update(notice=sent["notice"], delivered=sent["delivered"], errors=sent["errors"])
            if not sent["delivered"]:
                out["reason"] = "held" if sent["held"] else "not_delivered"
                return out
            out["notified"] = len(delta["new"])
        else:
            out["reason"] = "no_new_items"
            for h in _open_feedback_notices(sr):
                if (h.get("origin") or {}).get("source") == "reconcile":
                    hitl_items.close_item(sr, h["id"], reason="superseded", by="feedback")
        if delta["new"] or (delta["stale"] and not warnings):
            feedback_mod.commit_notified(conf, sr, delta["current"], shrink=not warnings, now_dt=now_dt)
    return out


def _resolve_trusted_origin(
    db,
    project: str | None,
    work_item_id: str | None,
    channel_origin_arg: str | None,
    *,
    delivery_cfg: dict | None = None,
) -> tuple[dict | None, list[str], dict | None]:
    """Validate `--channel-origin` against origins stored on `work_item_id`'s private feedback sidecar (G2)."""
    raw_origin = work_items.parse_json_arg(channel_origin_arg, "--channel-origin") if channel_origin_arg else None
    validated_origin = inputs_mod.validate_channel_origin(raw_origin) if raw_origin is not None else None
    trusted_origin = None
    item_repos: list[str] = []
    ref_item: dict | None = None
    if work_item_id:
        q_ref = work_items.WorkItems(db, project, None, delivery_cfg=delivery_cfg)
        ref_item, _ = q_ref.load(work_item_id)
        item_repos = list(ref_item.get("repos") or [])
        stored_origins = [o for o in [ref_item.get("channel_origin")] if isinstance(o, dict)] + [
            r["channel_origin"] for r in (ref_item.get("reports") or [])
            if isinstance(r, dict) and isinstance(r.get("channel_origin"), dict)
        ]
        if validated_origin is not None:
            matched_origin = None
            for so in stored_origins:
                if so.get("adapter") != validated_origin.get("adapter"):
                    continue
                if so.get("conversation_type") != validated_origin.get("conversation_type"):
                    continue
                conv_type = so.get("conversation_type")
                has_conv_id = bool(validated_origin.get("conversation_id"))
                if conv_type == "direct":
                    if (
                        (has_conv_id and so.get("conversation_id") == validated_origin.get("conversation_id"))
                        or (validated_origin.get("actor_id") and so.get("actor_id") == validated_origin.get("actor_id"))
                    ):
                        matched_origin = so
                        break
                elif has_conv_id and so.get("conversation_id") == validated_origin.get("conversation_id"):
                    matched_origin = so
                    break
            if matched_origin is not None:
                trusted_origin = matched_origin
        elif stored_origins:
            trusted_origin = stored_origins[0]
    return trusted_origin, item_repos, ref_item


def run(a):
    warnings = []
    if a.cmd in pure.COMMANDS:
        return pure.run_pure(a.cmd, read_payload(a.payload)), warnings
    if a.cmd == "gate" and a.gcmd == "pre-release":
        pre = work_items.collect_pre_release_items(data_mod.Data(a.db), a.work_item)
        return {
            **pre,
            "summary": {
                "hard_total": len(pre["hard"]),
                "hard_open": len(pre["open_hard"]),
                "soft_total": len(pre["soft"]),
                "soft_open": len(pre["open_soft"]),
                "unconfirmed": len(pre["unconfirmed"]),
                "release_blocked": bool(pre["open_hard"]),
                "completion_total": len(pre.get("completion") or []),
                "completion_open": len(pre.get("open_completion") or []),
                "completion_blocked": bool(pre.get("open_completion")),
            },
        }, warnings
    if a.cmd == "gate" and a.gcmd == "checks":
        if a.gccmd == "add":
            mpath = release_checks_mod.resolve_manifest_path(a.evidence, a.checks)
            return release_checks_mod.add_check(
                mpath,
                check_id=a.check_id,
                when=a.when,
                mode=a.mode,
                verify=a.verify,
                fallback=a.fallback,
                title=a.title,
                requirement_id=a.requirement_id,
            ), warnings
        if a.gccmd == "list":
            mpath = release_checks_mod.resolve_manifest_path(a.evidence, a.checks)
            return release_checks_mod.list_checks(mpath, a.evidence), warnings
        if a.gccmd == "record":
            return release_checks_mod.record_check(
                a.evidence,
                check_id=a.check_id,
                status=a.status,
                proof=a.proof,
                by=a.by,
                checks_path=a.checks,
            ), warnings
        if a.gccmd == "escalate":
            conf = cfg.load(a.config)
            db = data_mod.Data(a.db)
            rules = _load_effective_rules(conf.rules_path)
            return release_checks_mod.escalate_check(
                db,
                a.evidence,
                check_id=a.check_id,
                work_item_ref=a.work_item,
                reason=a.reason,
                by=a.by,
                checks_path=a.checks,
                title=a.title,
                priority=a.priority,
                rules=rules,
                project=conf.project,
                delivery_cfg=conf.delivery,
            ), warnings
    if a.cmd == "gate" and a.gcmd == "check":
        if a.work_item is not None and gates.valid_work_item_ref(a.work_item) is None:
            raise gates.GateError("usage", f"invalid --work-item reference: {a.work_item!r}")
        ok, message, phase = gates.check(a.evidence, a.phase, resolve=acceptance.resolver(a.config, a.db),
                                         runs=testing.RunLookup.open(a.config, a.db), here=a.root)
        if not ok:
            sys.stderr.write(message + "\n")
            raise gates.GateError("gate", message)
        db = data_mod.Data(a.db)
        pre_release, pre_warns = _check_gate_pre_release(
            db, a.evidence, phase, work_item=a.work_item,
        )
        if phase in gates.PRE_RELEASE_BLOCK_PHASES:
            try:
                _, rc_warns = gates.evaluate_release_checks_gate(
                    a.evidence, phase, checks_path=a.checks, db=db,
                )
            except gates.GateError as exc:
                merged_warns = [*pre_warns]
                for w in exc.extra.get("warnings") or []:
                    if w not in merged_warns:
                        merged_warns.append(w)
                sys.stderr.write(f"{exc}\n")
                for w in merged_warns:
                    sys.stderr.write(w + "\n")
                extra = dict(exc.extra)
                if merged_warns:
                    extra["warnings"] = merged_warns
                raise gates.GateError(exc.code, str(exc), extra=extra) from exc
            pre_warns.extend(rc_warns)
        sys.stderr.write(message + "\n")
        for w in pre_warns:
            sys.stderr.write(w + "\n")
        warnings.extend(pre_warns)
        out = {"pass": True, "message": message}
        if pre_warns:
            out["notes"] = pre_warns
        if pre_release and (pre_release["hard"] or pre_release["soft"] or pre_release.get("completion")):
            out["pre_release"] = pre_release
        return out, warnings
    if a.cmd == "personal-main":
        repo_path = personal_main.resolve_repo(a.repo)
        pm_conf = cfg.load(a.config, cwd=repo_path)
        if a.pmcmd == "status":
            return personal_main.status(
                pm_conf, repo_arg=str(repo_path), remote=a.remote, base=a.base,
                prefix=a.prefix, user=a.user, branches=a.branch,
            )
        return personal_main.sync(
            pm_conf, repo_arg=str(repo_path), remote=a.remote, base=a.base,
            prefix=a.prefix, user=a.user, branches=a.branch,
            dry_run=a.dry_run, no_fetch=a.no_fetch, no_push=a.no_push, archive=a.archive,
        )
    if a.cmd == "branches":
        return run_branches(a)
    if a.cmd == "worktree":
        return run_worktree(a), warnings
    if a.cmd == "delivery":
        return run_delivery(a), warnings
    if a.cmd == "self-apply":
        kw = {"origin": a.origin} if a.origin != "accepted" else {}
        return self_apply_mod.for_command(feedback_mod._loome_source_checkout(), a.branch, **kw), warnings
    if a.cmd == "evolve":
        return run_evolve(a), warnings
    if a.cmd == "model-tiers":
        return run_model_tiers(a), warnings
    if a.cmd == "autopilot":
        return run_autopilot(a)
    if a.cmd == "run" and a.rcmd == "request-show":
        return run_request_show(a)
    if a.cmd == "run" and a.rcmd in ("send", "stop", "retry", "abandon", "release"):
        return _run_control_idempotent(a)
    if a.cmd in ("status", "workbench"):
        return run_landscape(a)
    if a.cmd == "metrics":
        sr = cfg.state_root()
        if sr is None:
            raise telemetry_mod.TelemetryError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
        return telemetry_mod.snapshot(
            sr,
            window_min=a.window_min,
            active_min=a.active_min,
            host=a.host,
            refresh=not a.no_refresh,
            include_sysmon=not a.no_sysmon,
            db_path=Path(a.db_path).expanduser() if a.db_path else None,
        ), warnings
    if a.cmd == "stops":
        return run_stops(a), warnings
    if a.cmd == "run" and a.rcmd in ("start", "create") and getattr(a, "retry_request", None) is not None:
        return _run_quota_idempotent(a)
    if a.cmd in ("quota", "run"):
        return quota_runs.dispatch(a, cfg.state_root())
    if a.cmd == "lease":
        return leases.run(lease_dir(a), a.lcmd, a), warnings
    if a.cmd == "hitl" and a.hitlcmd in ("list", "flush", "show", "answer", "sweep", "batch-recommend"):
        return run_hitl(a, warnings=warnings), warnings
    if a.cmd == "wait":
        return run_wait(a), warnings
    if a.cmd == "observe":
        sr = cfg.state_root()
        if sr is None:
            raise observations_mod.ObservationError(
                "no state root found (set LOOME_STATE_ROOT or install loome)", "usage"
            )
        if a.ocmd == "add":
            return observations_mod.add_observation(
                sr,
                kind=a.kind,
                summary=a.summary,
                source=a.source,
                evidence_ref=a.evidence_ref,
                repos=a.repo,
                scopes=a.scope,
                suggested_owner=a.suggested_owner,
                severity=a.severity,
                fingerprint=a.fingerprint,
                at=a.at,
                force=a.force,
            ), warnings
        if a.ocmd == "list":
            return observations_mod.list_observations(
                sr,
                statuses=a.status,
                kinds=a.kind,
                owners=a.owner,
                severities=a.severity,
                repos=a.repo,
                limit=a.limit,
            ), warnings
        if a.ocmd == "update-status":
            return observations_mod.update_status(
                sr,
                a.id,
                a.status,
                reason=a.reason,
                promoted_to=a.promoted_to,
                suppress=a.suppress,
                cooldown_days=a.cooldown_days,
            ), warnings
        if a.ocmd == "drop":
            return observations_mod.update_status(
                sr,
                a.id,
                "dropped",
                reason=a.reason,
                suppress=a.suppress,
                cooldown_days=a.cooldown_days,
            ), warnings
        if a.ocmd == "promote":
            return observations_mod.update_status(
                sr,
                a.id,
                "promoted",
                reason=a.reason,
                promoted_to=a.promoted_to,
            ), warnings
        return observations_mod.prune_observations(sr, retention_days=a.days), warnings
    if a.cmd == "assets":
        proj_root = (
            Path(a.project_root).expanduser().resolve()
            if a.project_root
            else (cfg.git_toplevel(Path.cwd()) or Path.cwd().resolve())
        )
        reg_override = Path(a.registry).expanduser() if a.registry else None
        if a.acmd == "scan":
            def _make_store_checks_provider():
                project_slug = cfg.load(
                    a.config,
                    cwd=proj_root,
                    ignore_env=bool(a.project_root and not a.config),
                ).project
                if not project_slug:
                    return None
                def _provider():
                    try:
                        return data_mod.Data(a.db, no_sync=True).q(kind="check", project=project_slug)
                    except data_mod.DataError as exc:
                        if exc.code == "uninitialized":
                            return []
                        raise
                return _provider
            checks_provider = (
                _make_store_checks_provider()
                if (not a.no_checks and not (proj_root / assets_mod.RECORDS_REL).is_file())
                else None
            )
            return assets_mod.scan_stock(
                proj_root,
                registry=reg_override,
                state_root=cfg.state_root(),
                doc_dirs=a.doc_dir,
                rule_files=a.rule_file,
                include_checks=not a.no_checks,
                checks_provider=checks_provider,
                register=a.register_stock,
                telemetry_enabled_at=a.telemetry_enabled_at,
            ), warnings
        if a.acmd == "register":
            return assets_mod.register_asset(
                proj_root,
                path_or_ref=a.path_or_ref,
                asset_type=a.asset_type,
                origin=a.origin,
                status=a.status,
                anchors=a.anchor,
                origin_signal_fingerprint=a.origin_signal_fingerprint,
                baseline_commit=a.baseline_commit,
                verified_commit=a.verified_commit,
                registry=reg_override,
            ), warnings
        if a.acmd == "list":
            return assets_mod.list_assets(
                proj_root,
                registry=reg_override,
                asset_types=a.type,
                origins=a.origin,
                statuses=a.status,
            ), warnings
        if a.acmd == "transition":
            return assets_mod.transition_asset(
                proj_root,
                a.id,
                a.target_status,
                registry=reg_override,
                confirm=a.confirm,
                reason=a.reason,
                verified_commit=a.verified_commit,
                refresh_verified=a.refresh_verified,
            ), warnings
        if a.acmd == "drift":
            return assets_mod.check_drift(
                proj_root,
                registry=reg_override,
                asset_ids=a.asset,
                head_ref=a.head,
                mark_suspect=a.mark_suspect,
            ), warnings
        if a.acmd == "evaluate-rules":
            metrics_by_ref = None
            if a.metrics:
                mpath = Path(a.metrics).expanduser()
                if not mpath.is_file():
                    raise assets_mod.AssetError(f"metrics file not found: {mpath}", "usage")
                try:
                    raw_text = mpath.read_text(encoding="utf-8")
                except OSError as exc:
                    raise assets_mod.AssetError(f"cannot read metrics file {mpath}: {exc}", "invalid") from exc
                try:
                    loaded = json.loads(raw_text)
                except ValueError as exc:
                    raise assets_mod.AssetError(f"invalid JSON in metrics file {mpath}: {exc}", "invalid") from exc
                if not isinstance(loaded, dict):
                    raise assets_mod.AssetError("metrics file must be a JSON object", "invalid")
                metrics_by_ref = loaded
            return assets_mod.evaluate_rules(
                proj_root,
                state_root=cfg.state_root(),
                registry=reg_override,
                metrics_by_ref=metrics_by_ref,
                budget_chars=a.budget_chars,
                budget_tokens=a.budget_tokens,
                warning_ratio=a.warning_ratio,
                shadow_min_days=a.shadow_min_days,
                shadow_max_days=a.shadow_max_days,
                quiet_days=a.quiet_days,
                apply=a.apply,
            ), warnings
        sr = cfg.state_root()
        if sr is None:
            raise assets_mod.AssetError(
                "no state root found (set LOOME_STATE_ROOT or install loome)", "usage"
            )
        if a.acmd == "record-read":
            return assets_mod.record_read(
                sr,
                proj_root,
                host=a.host,
                session_id=a.session_id,
                tool_call_id=a.tool_call_id,
                path_or_ref=a.path_or_ref,
                access_kind=a.access_kind,
                registry=reg_override,
                at=a.at,
            ), warnings
        return assets_mod.health_summary(
            proj_root,
            sr,
            registry=reg_override,
            telemetry_enabled_at=a.telemetry_enabled_at,
        ), warnings
    conf = cfg.load(a.config)
    if a.cmd == "ports":
        return ports_command(conf, a), warnings
    db = data_mod.Data(a.db, no_sync=(a.cmd == "work-item" or getattr(a, "no_sync", False)))
    if a.cmd == "digest":
        sr = cfg.state_root()
        if sr is None:
            raise digest_router_mod.DigestError(
                "no state root found (set LOOME_STATE_ROOT or install loome)", "usage"
            )
        return digest_router_mod.build_digest(
            sr,
            db=db,
            owners=a.owner,
            limit=a.limit,
            write=a.write,
        ), warnings
    if a.cmd == "config":
        return {**conf.summary(), "data_cli": str(db.cli),
                "sources": list(work_items.sources())}, warnings
    if a.cmd == "pipeline":
        out = pipeline_mod.resolve_signal_hosts(pipeline_mod.status(conf))
        warnings.extend(out.get("warnings") or [])
        return out, warnings
    if a.cmd == "gate":
        out, adv_warns = advance(conf, db, a)
        warnings.extend(adv_warns)
        return out, warnings
    if a.cmd == "test":
        out = test_command(conf, db, a)
        if a.tcmd == "run" and not out.get("counts"):
            warnings.append(f"{out['alias']}: the output gave no test counts, so the tests gate cannot accept it; "
                            f"set delivery.tests.{a.repo}.count (docs/tests.md)")
        if a.tcmd in ("run", "record") and not out.get("met_expectation"):
            want = "fail on its tests" if out.get("expect") == "fail" else "pass"
            warnings.append(f"{out['alias']}: expected the tests to {want}, got {out['outcome']}")
        return out, warnings
    if a.cmd == "tasks":
        parent_wi = db.get(a.work_item)
        if parent_wi["kind"] != "work_item":
            raise work_items.WorkItemError(f"{a.work_item} is a {parent_wi['kind']}, not a work_item", "usage")
        children = db.q(kind="work_item", parent=parent_wi["id"])
        return {"work_item": {**data_mod.numbers(parent_wi), "id": parent_wi["id"], "alias": parent_wi["alias"],
                              "title": parent_wi["data"].get("title")},
                "tasks": children}, warnings
    if a.cmd == "decisions":
        return decision_check.check(db, a.work_item, a.path), warnings
    if a.cmd == "decisions_promote":
        repo_roots: dict[str, Path] = {}
        for item in a.repo_root or []:
            rname, sep, rpath = item.partition("=")
            if not sep or not rname or not rpath:
                raise decision_promote.DecisionPromoteError(
                    f"--repo-root {item!r} must be REPO=PATH", "usage"
                )
            repo_roots[rname] = Path(rpath).expanduser()
        res, p_warnings = decision_promote.promote(
            conf, db, a.work_item,
            release=a.release,
            target_branch=a.target_branch,
            confirm=a.confirm,
            repo_roots=repo_roots or None,
        )
        warnings.extend(p_warnings)
        return res, warnings
    if a.cmd == "signals":
        sr = cfg.state_root()
        if sr is None:
            raise signals_mod.SignalError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
        if a.scmd == "import":
            res = signals_mod.import_events(sr, Path(a.src).expanduser(), retention_days=a.retention_days)
            warnings.extend(res.get("errors") or [])
            return res, warnings
        if a.scmd == "prune":
            return signals_mod.prune_events(sr, retention_days=a.days), warnings
        pipe_th = ((conf.delivery.get("pipeline") or {}).get("thresholds")
                   if isinstance(conf.delivery.get("pipeline"), dict) else None)
        th = dict(pipe_th) if isinstance(pipe_th, dict) else {}
        if a.window_days is not None:
            th["window_days"] = a.window_days
        if a.group_count is not None:
            th["group_count"] = a.group_count
        if a.group_sessions is not None:
            th["group_sessions"] = a.group_sessions
        evs = signals_mod.load_events(sr)
        return signals_mod.group_events(evs, thresholds=th, state_root=sr if a.write else None), warnings
    if a.cmd == "checks":
        if a.ccmd == "add":
            return checks_mod.add(
                conf, db,
                kind=a.kind, title=a.title, statement=a.statement,
                derived_from=a.derived_from, level=a.level, when=a.when,
                scopes=a.scopes,
                impl=checks_mod._parse_json_or_text(a.impl),
                oracle_evidence=checks_mod._parse_json_or_text(a.oracle_evidence),
                guard_target=a.guard_target,
                verify=a.verify, manual_reason=a.manual_reason,
            ), warnings
        if a.ccmd == "transition":
            return checks_mod.transition(
                conf, db, a.ref, a.status,
                approved_by=a.approved_by,
                approval_words=a.approval_words,
                oracle_evidence=checks_mod._parse_json_or_text(a.oracle_evidence),
                reason=a.reason,
            ), warnings
        if a.ccmd == "sync":
            return checks_mod.sync(conf, db, dry_run=a.dry_run), warnings
        if a.ccmd == "select":
            root = checkout(a) if (a.diff or a.head_ref) else None
            return checks_mod.select(
                conf, db, repo=a.repo, base=a.diff, root=root,
                paths=a.path, item=a.item, head_ref=a.head_ref,
            ), warnings
        if a.ccmd == "record":
            return checks_mod.record(
                conf, db,
                from_findings=a.from_findings, check_ref=a.check_ref,
                outcome=a.outcome, acted=a.acted, ignored=a.ignored,
                testrun=a.testrun, commit=a.commit,
                waived_by=a.waived_by, reason=a.reason, by=a.by,
                evidence_path=a.evidence,
                approval_words=a.approval_words, proof=a.proof,
                root=checkout(a) if (a.repo or a.root) else None,
            ), warnings
        root = checkout(a) if (a.diff or a.head_ref) else (Path(a.root).expanduser() if a.root else None)
        parsed_results = checks_mod._parse_json_or_text(a.results) if a.results else None
        if parsed_results is not None and not isinstance(parsed_results, dict):
            raise checks_mod.ChecksError("--results must be a JSON object", "usage")
        out = checks_mod.verify(
            conf, db, repo=a.repo, base=a.diff, root=root,
            paths=a.path, item=a.item, evidence_path=a.evidence,
            findings_paths=a.findings, results=parsed_results,
            head_ref=a.head_ref,
        )
        if out.get("blocked"):
            raise checks_mod.ChecksError(
                f"merge check failed ({len(out['violations'])} violation(s))",
                "merge_check",
                result=out,
            )
        return out, warnings
    if a.cmd == "feedback":
        sr = cfg.state_root()
        if sr is None:
            raise feedback_mod.FeedbackError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
        if a.fcmd == "reconcile":
            out = feedback_mod.reconcile(conf, db, sr, retention_days=a.retention_days,
                                         since_days=a.since_days,
                                         prune_triggers=not a.no_trigger_gc)
            warnings.extend(out.pop("warnings", []) or [])
            if a.notify:
                out["notify"] = feedback_notify_new(conf, sr, out, warnings=warnings)
            return out, warnings
        if a.fcmd == "digest":
            out = feedback_mod.digest_backlog(
                conf, db, sr,
                batch_size=a.batch_size,
                max_batches=a.max_batches,
                apply=a.apply,
                prune_triggers=not a.no_trigger_gc,
            )
            warnings.extend(out.pop("warnings", []) or [])
            return out, warnings
        if a.fcmd == "notify":
            body_path = Path(a.body_file)
            if body_path.is_symlink() or not body_path.is_file():
                raise feedback_mod.FeedbackError(f"--body-file {a.body_file!r} is not a regular file", "usage")
            body = body_path.read_text(encoding="utf-8")
            if not body.strip():
                raise feedback_mod.FeedbackError("--body-file is empty", "usage")
            with feedback_mod.notify_lock(sr):
                return feedback_open_notice(conf, sr, a.title or "反馈汇总", body), warnings
        if a.fcmd == "draft":
            extra: dict[str, str] = {}
            for pair in a.field or []:
                if "=" not in pair:
                    raise feedback_mod.FeedbackError(f"--field {pair!r} must be KEY=VALUE", "usage")
                k, v = pair.split("=", 1)
                extra[k] = v
            return feedback_mod.draft_issue(
                conf, sr, a.fingerprint,
                title=a.title, extension=a.extension, extra_fields=extra,
            ), warnings
        if a.fcmd == "record":
            return feedback_mod.record_gui(
                conf, sr, a.fingerprint,
                confirm=a.confirm, issue_url=a.issue_url, comment_url=a.comment_url,
            ), warnings
        return feedback_mod.send_issue(
            conf, sr, a.fingerprint,
            confirm=a.confirm, draft_path=a.draft, draft_sha256=a.draft_sha256, dry_run=a.dry_run,
        ), warnings
    if a.cmd == "inputs":
        sr = cfg.state_root()
        if sr is None:
            raise inputs_mod.InputLedgerError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
        if a.inpcmd == "add":
            origin = work_items.parse_json_arg(a.channel_origin, "--channel-origin") if a.channel_origin else None
            entry = {
                "adapter": a.adapter,
                "source": a.source,
                "ref": a.ref,
                "summary": a.summary,
                "actor_slug": a.actor,
                "display_name": a.display_name,
                "channel_origin": origin,
                "repos": a.repo or [],
                "at": a.received_at,
                "disposition": a.disposition,
                "input_id": a.input_id,
                "project": conf.project,
            }
            return inputs_mod.append_input(sr, entry, retention_days=a.retention_days), warnings
        if a.inpcmd == "q":
            return inputs_mod.query_inputs(
                sr,
                adapter=a.adapter,
                actor=a.actor,
                conversation_id=a.conversation_id,
                disposition=a.disposition,
                text=a.text,
                since_days=a.since_days,
                limit=a.limit,
            ), warnings
        if a.inpcmd == "prune":
            return inputs_mod.prune_inputs(sr, retention_days=a.days), warnings
        # promote
        inp = inputs_mod.get_input(sr, a.input_id)
        rules_path = conf.rules_path
        rules = _load_effective_rules(rules_path)
        q = work_items.WorkItems(db, conf.project, rules, delivery_cfg=conf.delivery)
        origin = inp.get("channel_origin")
        if a.target_work_item:
            rep = q.attach_report(
                a.target_work_item,
                source=inp.get("source") if inp.get("source") in work_items.sources() else "other",
                report_ref=inp.get("ref") or inp["input_id"],
                input_id=inp["input_id"],
                requester=(origin or {}).get("actor_slug"),
                display_name=(origin or {}).get("display_name"),
                channel_origin=origin,
                received_at=inp.get("at"),
                note=inp.get("summary"),
                by=a.by,
            )
            disp = inputs_mod.mark_disposition(
                sr, inp["input_id"], f"attached_to:{rep['alias']}", work_item_ref=rep["alias"],
            )
            return {"action": "attached", "input": disp, "work_item": rep}, warnings
        src = inp.get("source") if inp.get("source") in work_items.sources() else "manual"
        add_args = SimpleNamespace(
            source=src,
            ref=inp.get("ref") or inp["input_id"],
            title=(a.title or inp.get("summary") or inp["input_id"])[:120],
            summary=inp.get("summary") or "",
            requester=(origin or {}).get("actor_slug"),
            assignee=None,
            type=a.type or work_items.DEFAULT_TYPE,
            kind=None,
            parent=None,
            visibility="private",
            status="intake",
            repo=a.repo or inp.get("repos") or [],
            priority=None,
            link=[],
            received_at=inp.get("at"),
            due=None,
            trigger=None,
            derived_from=[],
            depends_on=[],
            subject_version=None,
            bucket="work",
            channel_origin=origin,
            callback=[],
            input_id=inp["input_id"],
            by=a.by,
        )
        created = q.add(add_args)
        if not created.get("duplicate_ref"):
            item_p, _ = q.load(created["id"])
            cb_res = callbacks_mod.emit_event(conf, db, sr, "work_item.created", work_item=item_p)
            if cb_res.get("fired"):
                created["callbacks"] = cb_res["fired"]
        _maybe_drop_prep_wake(sr, q, created.get("id"))
        disp = inputs_mod.mark_disposition(
            sr, inp["input_id"], f"promoted_to:{created['alias']}", work_item_ref=created["alias"],
        )
        return {"action": "promoted", "input": disp, "work_item": created}, warnings
    if a.cmd == "handoff":
        sr = cfg.state_root()
        if sr is None:
            raise handoff_drafts.HandoffError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
        handoff_cfg = conf.delivery.get("handoff") if isinstance(conf.delivery.get("handoff"), dict) else {}
        if a.hcmd == "draft":
            trusted_origin, draft_repos, _ref_item = _resolve_trusted_origin(
                db, conf.project, a.work_item_id, a.channel_origin, delivery_cfg=conf.delivery,
            )
            return handoff_drafts.create_draft(
                sr,
                adapter=a.adapter,
                target_kind=a.target_kind,
                target=a.target,
                body=a.body,
                title=a.title,
                trust_zone=a.trust_zone,
                mention=a.mention,
                work_item_id=a.work_item_id,
                callback_id=a.callback_id,
                event_name=a.event_name,
                hitl_type=a.hitl_type,
                channel_origin=trusted_origin,
                idempotency_key=a.idempotency_key,
                handoff_cfg=handoff_cfg,
                repos=draft_repos,
                by=a.by,
            ), warnings
        if a.hcmd == "list":
            return handoff_drafts.list_drafts(sr, status=a.status, work_item_id=a.work_item_id), warnings
        if a.hcmd == "show":
            return handoff_drafts.get_draft(sr, a.draft_id), warnings
        if a.hcmd == "edit":
            return handoff_drafts.edit_draft(
                sr, a.draft_id, body=a.body, title=a.title, mention=a.mention,
                handoff_cfg=handoff_cfg, by=a.by,
            ), warnings
        if a.hcmd == "reject":
            return handoff_drafts.reject_draft(
                sr, a.draft_id, reason=a.reason, cooldown_days=a.cooldown_days, by=a.by,
            ), warnings
        if a.hcmd == "defer":
            return handoff_drafts.defer_draft(
                sr, a.draft_id, revisit_at=a.revisit_at, reason=a.reason, by=a.by,
            ), warnings
        return handoff_drafts.send_draft(
            sr, a.draft_id, confirm=a.confirm, sha256=a.sha256, dry_run=a.dry_run,
            relay=bool(getattr(a, "relay", False)),
            loome_root=LOOME_ROOT, handoff_cfg=handoff_cfg, by=a.by,
        ), warnings
    if a.cmd == "hitl":
        sr = cfg.state_root()
        wi_item = None
        if a.work_item:
            q = work_items.WorkItems(db, conf.project, None, delivery_cfg=conf.delivery)
            wi_item, _ = q.load(a.work_item)
        return handoff_routing.resolve_hitl_route(
            conf.delivery,
            a.hitl_type,
            work_item=wi_item,
            repo=a.repo,
            priority=a.priority,
            interactive_active=a.interactive,
            state_root=sr,
        ), warnings
    if a.cmd == "archive":
        sr = cfg.state_root()
        if sr is None:
            raise callbacks_mod.CallbackError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
        return callbacks_mod.list_archive(sr, limit=a.limit, source=a.source, work_item_id=a.work_item_id), warnings
    if a.cmd == "callbacks":
        sr = cfg.state_root()
        if sr is None:
            raise callbacks_mod.CallbackError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
        if a.cbcmd in ("list", "outbox"):
            return callbacks_mod.list_outbox(sr, work_item_id=a.work_item_id, status=a.status, event_name=a.event), warnings
        if a.cbcmd == "relay":
            handoff_cfg = conf.delivery.get("handoff") if isinstance(conf.delivery.get("handoff"), dict) else {}
            if a.cbrelaycmd == "list":
                return callback_relay.list_relay(
                    sr, adapter=a.adapter, status=a.status, work_item_id=a.work_item_id, limit=a.limit,
                ), warnings
            if a.cbrelaycmd == "show":
                return callback_relay.get_relay(sr, a.relay_id), warnings
            if a.cbrelaycmd == "ack":
                return callback_relay.ack_relay(
                    sr, a.relay_id, status=a.status, by=a.by,
                    external_ref=a.external_ref, error=a.error,
                ), warnings
            if a.mode != "auto":
                raise callback_relay.RelayError(
                    "direct `callbacks relay enqueue --mode draft` is disallowed without a reviewed draft and payload_sha256; "
                    "create a draft and confirm with `delivery.py handoff send <draft-id> --confirm --sha256 <sha256> --by <user> --relay`",
                    "confirm_required",
                )
            trusted_origin, item_repos, ref_item = _resolve_trusted_origin(
                db, conf.project, a.work_item_id, a.channel_origin, delivery_cfg=conf.delivery,
            )
            eff_mode = callbacks_mod.resolve_callback_mode(
                {"mode": None}, ref_item, conf.delivery, adapter_name=a.adapter, loome_root=LOOME_ROOT,
            )
            if eff_mode != "auto":
                raise callback_relay.RelayError(
                    f"callbacks relay enqueue --mode auto rejected: project callback policy resolves to {eff_mode!r}; "
                    "create a draft and confirm with `delivery.py handoff send <draft-id> --confirm --sha256 <sha256> --by <user> --relay`",
                    "mode_not_allowed",
                )
            return callback_relay.enqueue(
                sr,
                adapter=a.adapter,
                target_kind=a.target_kind,
                target=a.target,
                body=a.body,
                title=a.title,
                mentions=a.mention,
                trust_zone=a.trust_zone,
                channel_origin=trusted_origin,
                work_item_id=a.work_item_id,
                event_name=a.event_name,
                mode=a.mode,
                confirmed_by="policy:auto",
                idempotency_key=a.idempotency_key,
                repos=item_repos,
                handoff_cfg=handoff_cfg,
            ), warnings
        if a.cbcmd == "backfill":
            create_drafts = bool(a.draft or a.apply or a.auto_deliver)
            auto_deliver = False if a.draft else bool(a.apply or a.auto_deliver)
            return callbacks_mod.backfill_completed(
                conf, db, sr,
                sources=a.source,
                limit=a.limit,
                create_drafts=create_drafts,
                auto_deliver=auto_deliver,
            ), warnings
        wi_item = None
        parent_rec = None
        if a.work_item:
            q = work_items.WorkItems(db, conf.project, None, delivery_cfg=conf.delivery)
            wi_item, _ = q.load(a.work_item)
        if a.parent:
            parent_rec = db.get(a.parent)
        ctx = work_items.parse_json_arg(a.context, "--context") if a.context else None
        return callbacks_mod.emit_event(
            conf, db, sr, a.event, work_item=wi_item, parent_rec=parent_rec,
            context=ctx, force_draft=bool(a.draft),
        ), warnings
    rules_path = Path(a.rules) if a.rules else conf.rules_path
    try:
        sr = cfg.state_root()
    except Exception as exc:  # noqa: BLE001 - callbacks are optional when loome.json is malformed
        if exc.__class__.__name__ != "LoomeError":
            raise
        sr = None
    rules = _load_effective_rules(rules_path)
    q = work_items.WorkItems(db, conf.project, rules, delivery_cfg=conf.delivery)
    do_sync = not getattr(a, "no_sync", False)
    if a.icmd == "add":
        res = q.add(a)
        if sr is not None and not res.get("duplicate_ref"):
            item, _ = q.load(res["id"])
            fired: list[dict] = []
            fired.extend(callbacks_mod.emit_event(conf, db, sr, "work_item.created", work_item=item).get("fired") or [])
            if res.get("status") == "ready":
                fired.extend(callbacks_mod.emit_event(conf, db, sr, "work_item.ready", work_item=item).get("fired") or [])
            if fired:
                res["callbacks"] = fired
        if res.get("status") == "ready" or (res.get("rule_match") or {}).get("auto_start"):
            wake_files.drop(sr, f"intake-{res.get('id')}")
        _maybe_drop_prep_wake(sr, q, res.get("id"))
        warnings.extend(q.notes)
        if do_sync:
            raw_tel = (a.source == "telemetry" and not res.get("regressed")
                       and res.get("status") not in PROMOTED_WORK_ITEM_STATES)
            warnings.extend(work_item_sync.after_write(a.db, raw_telemetry=raw_tel))
        return res, warnings
    if a.icmd == "collect":
        if do_sync and not a.dry_run:
            _pulled, sync_warn = work_item_sync.pull_if_stale(a.db)
            warnings.extend(sync_warn)
        res = q.collect(sources=a.source, dry_run=a.dry_run)
        warnings.extend(res.pop("warnings", []) or [])
        if not a.dry_run:
            _emit_collected_intake_events(conf, db, sr, q, res.get("items") or [], warnings=warnings)
            closed_hitl = _close_reconciled_hitl(sr, res.get("reconciled_items") or [], warnings=warnings)
            if closed_hitl:
                res["closed_hitl"] = closed_hitl
            if do_sync and (res.get("added") or res.get("reconciled") or res.get("reopened")):
                warnings.extend(work_item_sync.after_write(a.db))
        return res, warnings
    if a.icmd == "list":
        if do_sync:
            _pulled, sync_warn = work_item_sync.pull_if_stale(a.db)
            warnings.extend(sync_warn)
        need_auto_check = a.view in (None, "decide", "triage", "prep", "future", "snoozed")
        out = q.list(
            a.status, a.assignee, ready=a.ready, auto_start=a.auto_start, repos=a.repo,
            bucket=a.bucket, view=a.view, sources_filter=a.source,
            open_hitl=open_intake_hitl(sr) if a.view == "decide" else None, reason_code=a.reason_code,
            repro_cannot=repro_cannot(conf, sr) if need_auto_check else None,
            escalated_ids=landscape.escalated_work_item_ids(sr) if need_auto_check else None,
            pre_release=a.pre_release,
            parent=getattr(a, "parent", None),
            visibility=getattr(a, "visibility", None),
            types=getattr(a, "type", None),
            include_future=getattr(a, "include_future", False),
        )
        if q.held:
            warnings.append(f"{len(q.held)} bug(s) left out until the autopilot has tried to reproduce them: "
                            + ", ".join(data_mod.label(r) for r in q.held))
        warnings.extend(q.notes)
        warnings.extend(work_item_sync.conflict_warnings(db))
        return out, warnings
    if a.icmd == "next":
        if do_sync:
            _pulled, sync_warn = work_item_sync.pull_if_stale(a.db)
            warnings.extend(sync_warn)
        out = q.next(assignees=a.assignee, repos=a.repo)
        warnings.extend(work_item_sync.conflict_warnings(db))
        return out, warnings
    if a.icmd == "show":
        if do_sync:
            _pulled, sync_warn = work_item_sync.pull_if_stale(a.db)
            warnings.extend(sync_warn)
        return q.show(
            a.id,
            repro_cannot=repro_cannot(conf, sr),
            escalated_ids=landscape.escalated_work_item_ids(sr),
        ), warnings
    if a.icmd == "decide":
        res = q.decide(a)
        ev_name = f"work_item.{res['status']}"
        if res.get("status") == "ready" or res.get("queued_for_repro"):
            wake_files.drop(sr, f"intake-{res.get('id')}")
        if sr is not None and ev_name in callbacks_mod.EVENTS:
            item, _ = q.load(res["id"])
            cb_res = callbacks_mod.emit_event(conf, db, sr, ev_name, work_item=item)
            if cb_res.get("fired"):
                res["callbacks"] = cb_res["fired"]
        if do_sync:
            warnings.extend(work_item_sync.after_write(a.db))
        return res, warnings
    if a.icmd == "edit":
        out = q.edit(a)
        if out.get("repro_retry"):
            wake_files.drop(sr, f"intake-{out.get('id')}")
        _maybe_drop_prep_wake(sr, q, out.get("id"))
        if do_sync:
            warnings.extend(work_item_sync.after_write(a.db))
        return out, warnings
    if a.icmd == "repro":
        out = q.repro(a)
        if do_sync:
            warnings.extend(work_item_sync.after_write(a.db))
        return out, warnings
    if a.icmd == "start":
        if do_sync:
            res, sync_warn = work_item_sync.claim_start(q, a, conf.workdir, conf.root, a.db)
            warnings.extend(sync_warn)
        else:
            res = q.start(a, conf.workdir, conf.root)
        if sr is not None:
            item, _ = q.load(res["id"])
            parent_rec = db.get(res["parent"]) if res.get("parent") else None
            cb_res = callbacks_mod.emit_event(conf, db, sr, "work_item.in_progress", work_item=item, parent_rec=parent_rec)
            if cb_res.get("fired"):
                res["callbacks"] = cb_res["fired"]
            try:
                stops_mod.refresh_index(sr, stops_mod.index_records(db))
            except Exception:  # noqa: BLE001
                pass
        return res, warnings
    if a.icmd == "complete":
        res = q.complete(a)
        if sr is not None:
            item, _ = q.load(res["id"])
            cb_res = callbacks_mod.emit_event(conf, db, sr, "work_item.done", work_item=item)
            if cb_res.get("fired"):
                res["callbacks"] = cb_res["fired"]
        if do_sync:
            warnings.extend(work_item_sync.after_write(a.db))
        return res, warnings
    if a.icmd == "attach-report":
        res = q.attach_report(
            a.id, source=a.source, report_ref=a.ref, input_id=a.input_id,
            requester=a.requester, display_name=a.display_name,
            channel_origin=a.channel_origin, received_at=a.received_at,
            note=a.note, attachments=getattr(a, "attachment", None),
            links=getattr(a, "link", None), by=a.by,
        )
        if do_sync:
            warnings.extend(work_item_sync.after_write(a.db))
        return res, warnings
    if a.icmd == "media":
        if do_sync:
            _pulled, sync_warn = work_item_sync.pull_if_stale(a.db)
            warnings.extend(sync_warn)
        if a.mcmd == "list":
            return q.media_list(a.id), warnings
        if a.mcmd == "attach":
            res = q.media_attach(a.id, list(a.files or []), role=a.role, alt=a.alt, origin=a.origin)
            if do_sync:
                warnings.extend(work_item_sync.after_write(a.db))
            return res, warnings
        res = q.media_fetch(a.id)
        persisted = bool(res.pop("_persisted", False))
        warnings.extend(res.get("warnings") or ())
        if do_sync and persisted:
            warnings.extend(work_item_sync.after_write(a.db))
        return res, warnings
    if a.icmd == "archive":
        res = q.archive(a.id, by=a.by, reason=a.reason)
        if do_sync:
            warnings.extend(work_item_sync.after_write(a.db))
        return res, warnings
    if a.icmd == "spawn":
        res = q.spawn(
            a.id,
            to_space=a.to_space,
            title=a.title,
            summary=a.summary,
            wtype=a.type,
            lane=a.lane,
            priority=a.priority,
            repos=a.repo,
            depends_on=not a.no_depends_on,
            by=a.by,
        )
        if do_sync:
            warnings.extend(work_item_sync.after_write(a.db))
        return res, warnings
    if a.icmd == "archive-stale":
        res = q.archive_stale(
            bucket=a.bucket, days=a.days, by=a.by, dry_run=a.dry_run,
            include_work=a.include_work, confirm=a.confirm,
        )
        if do_sync and not a.dry_run and res.get("archived"):
            warnings.extend(work_item_sync.after_write(a.db))
        return res, warnings
    if a.icmd == "reconcile-merged":
        import math
        import stale_guardrails
        if not math.isfinite(a.min_age_hours) or a.min_age_hours < 0:
            raise work_items.WorkItemError("--min-age-hours must be a finite number >= 0", "usage")
        if a.commit_window < 1:
            raise work_items.WorkItemError("--commit-window must be >= 1", "usage")
        busy_ids: set[str] = set()
        if sr is not None:
            rstore_path = autopilot_mod.default_db_path(sr)
            if rstore_path.is_file():
                try:
                    busy_ids = autopilot_mod._busy(autopilot_mod.RunStore(rstore_path, read_only=True))
                except Exception:  # noqa: BLE001
                    busy_ids = set()
        res = stale_guardrails.reconcile_merged_items(
            q,
            resolve_repo=lambda name: resolve_repo(conf.root, name),
            busy_ids=busy_ids,
            apply=not a.dry_run,
            min_age_hours=a.min_age_hours,
            commit_window=a.commit_window,
        )
        if do_sync and not a.dry_run and res.get("flagged"):
            warnings.extend(work_item_sync.after_write(a.db))
        return res, warnings
    if a.icmd == "triage-telemetry":
        if a.stale_days is not None and a.stale_days < 1:
            raise work_items.WorkItemError("--stale-days must be an integer >= 1", "usage")
        tt_cfg = telemetry_triage_mod.effective_config(
            autopilot_config.load(sr) if sr is not None else None
        )
        if a.stale_days is not None:
            tt_cfg["stale_days"] = a.stale_days
        if a.priority is not None:
            tt_cfg["priority"] = a.priority
        hitl_open_fn = None
        if sr is not None and not a.dry_run:
            ctx = _hitl_ctx(a)

            def hitl_open_fn(**kw):
                orig = kw.get("origin") or {}
                wi_ref = str(orig.get("ref") or "telemetry")
                run_ref = str(orig.get("cluster_key") or orig.get("ref") or "telemetry")
                clean_kw = {k: v for k, v in kw.items() if k not in ("admission_class", "human_review_required")}
                created = hitl_items.request_acceptance(
                    sr,
                    work_item_id=wi_ref,
                    run_id=run_ref,
                    gate="telemetry_proposal",
                    **clean_kw,
                )
                hitl_items.notify(sr, created["id"], **ctx)
                return created
        res = telemetry_triage_mod.triage(
            q, sr=sr, config=tt_cfg, apply=not a.dry_run, by=a.by, hitl_open=hitl_open_fn,
        )
        if sr is not None and not a.dry_run:
            for p in res.get("promoted") or []:
                if p.get("id"):
                    wake_files.drop(sr, f"intake-{p['id']}")
        if do_sync and not a.dry_run and (res.get("archived") or res.get("promoted")):
            warnings.extend(work_item_sync.after_write(a.db))
        return res, warnings
    if a.icmd == "callback-add":
        res = q.add_callback(a.id, a.callback, by=a.by)
        if do_sync:
            warnings.extend(work_item_sync.after_write(a.db))
        return res, warnings
    if a.icmd == "prep-record":
        res = q.prep_record(a)
        if do_sync:
            warnings.extend(work_item_sync.after_write(a.db))
        return res, warnings
    if a.icmd == "push":
        if do_sync and not a.dry_run:
            _pulled, sync_warn = work_item_sync.pull_if_stale(a.db)
            warnings.extend(sync_warn)
        work_items.processor_config(conf.delivery.get("intake_processor"))
        res = intake_push(conf, q, sr, a)
        warnings.extend(q.notes)
        if do_sync and (res.get("pushed") or res.get("auto_declined")):
            warnings.extend(work_item_sync.after_write(a.db))
        return res, warnings
    if a.icmd == "prep-apply":
        res = q.prep_apply(a)
        emit_intake_callbacks(conf, db, sr, q, res)
        if do_sync:
            warnings.extend(work_item_sync.after_write(a.db))
        return res, warnings
    if a.icmd == "link":
        out = q.link(a, remove=False)
        if do_sync:
            warnings.extend(work_item_sync.after_write(a.db))
        return out, warnings
    if a.icmd == "unlink":
        out = q.link(a, remove=True)
        if do_sync:
            warnings.extend(work_item_sync.after_write(a.db))
        return out, warnings
    out = q.apply_all()
    if sr is not None and out:
        for matched_row in out:
            if matched_row.get("status") == "ready" or (matched_row.get("rule_match") or {}).get("auto_start"):
                wake_files.drop(sr, f"intake-{matched_row.get('id')}")
    if do_sync and out:
        warnings.extend(work_item_sync.after_write(a.db))
    return out, warnings


def lease_dir(a, required: bool = True) -> Path | None:
    """--lease-dir, then $LEASE_DIR, then <state-root>/runtime/leases."""
    value = getattr(a, "lease_dir", None) or os.environ.get("LEASE_DIR")
    if value:
        return Path(value).expanduser()
    root = cfg.state_root()
    if root is not None:
        return root / "runtime" / "leases"
    if required:
        raise leases.LeaseError("no lease directory: pass --lease-dir or set LEASE_DIR", "usage")
    return None


def ports_command(conf, a):
    spec = ports.load(conf.delivery)
    if a.pcmd == "list":
        return ports.listing(spec)
    out = ports.preflight(spec, a.service, a.holder, lease_dir(a, required=False), must_hold=a.pcmd == "run")
    if a.pcmd == "preflight":
        return out
    if not out["command"]:
        raise ports.PortsError(f"{a.service} declares no command; start it yourself on port {out['port']}",
                               "usage")
    # The server owns stdout from here on: the preflight result goes to stderr.
    sys.stderr.write(json.dumps({"schema": 1, "ok": True, "data": out}, ensure_ascii=False) + "\n")
    sys.stderr.flush()
    try:
        os.execvpe(out["command"][0], out["command"], {**os.environ, **out["env"]})
    except OSError as exc:
        raise ports.PortsError(f"cannot start {out['command'][0]}: {exc}", "exec") from exc


def _origin_summary(origin: dict) -> dict:
    keys = ("kind", "mode", "run_id", "outlet")
    return {k: origin[k] for k in keys if k in origin}


def _hitl_ctx(a) -> dict:
    try:  # routing and the G2 allowlist read project config; the commands still work without it
        delivery = cfg.load(a.config).delivery
    except cfg.ConfigError:
        delivery = {}
    handoff_cfg = delivery.get("handoff") if isinstance(delivery.get("handoff"), dict) else {}
    return {"loome_root": LOOME_ROOT, "handoff_cfg": handoff_cfg, "delivery_cfg": delivery}


def _load_h4_groups(
    sr: Path,
    db_arg: str | None,
    items: list[dict],
    *,
    strict: bool = False,
    warnings: list[str] | None = None,
) -> list[dict]:
    """Compute root-grouped, deduplicated H4 acceptance groups.

    When `strict=True` (write operations), store/DB read errors fail closed with `HitlError`.
    When `strict=False` (read-only `hitl list`), errors degrade with a warning.
    """
    h4_open = [i for i in items if i.get("status", "open") == "open" and acceptance.is_h4_item(i)]
    if not h4_open:
        return []
    runs_by_id: dict[str, dict] = {}
    db_path = autopilot_mod.default_db_path(sr)
    if db_path.is_file():
        try:
            store = autopilot_mod.RunStore(db_path, read_only=True)
            for row in store.list_runs(limit=autopilot_mod.BIG):
                runs_by_id[str(row["run_id"])] = row
        except (OSError, sqlite3.Error) as exc:
            msg = f"failed to read run store for H4 grouping: {exc}"
            if strict:
                raise hitl_items.HitlError(msg, "error") from exc
            if warnings is not None:
                warnings.append(msg)
            else:
                sys.stderr.write(f"warning: {msg}\n")
    wi_list: list[dict] = []
    db_client = None
    try:
        db_client = data_mod.Data(db_arg)
        wi_list = db_client.q(kind="work_item") or []
    except data_mod.DataError as exc:
        no_store = exc.code == "uninitialized" or (
            db_arg is None and exc.code == "usage" and "no loome install found" in str(exc)
        )
        if not no_store:
            msg = f"failed to read work_items for H4 grouping: {exc}"
            if strict:
                raise hitl_items.HitlError(msg, "error") from exc
            if warnings is not None:
                warnings.append(msg)
            else:
                sys.stderr.write(f"warning: {msg}\n")
        db_client = None
    return acceptance.group_h4_items(h4_open, runs_by_id, wi_list, db=db_client, state_root=sr)


def _close_superseded_h4(sr: Path, superseded_ids: list[str], by: str) -> list[str]:
    closed: list[str] = []
    for sid in superseded_ids:
        try:
            hitl_items.close_item(sr, sid, reason="superseded", answer=None, by=by)
            closed.append(sid)
        except hitl_items.HitlError as exc:
            if exc.code != "conflict":
                raise
    return closed


def _build_h4_rework_payload(
    sr: Path,
    item: dict,
    *,
    text: str | None,
    by: str,
    auto_rework: bool,
) -> dict:
    """Build structured `rework_requested` metadata from the run's kept review JSON (no prose regex)."""
    origin = item.get("origin") or {}
    run_id = origin.get("run_id")
    review_path: str | None = None
    if run_id:
        db_path = autopilot_mod.default_db_path(sr)
        if db_path.is_file():
            try:
                row = autopilot_mod.RunStore(db_path, read_only=True).get_run(str(run_id))
                ap = ((row or {}).get("start_args") or {}).get("autopilot") or {}
                if isinstance(ap, dict):
                    rev = ap.get("review")
                    if isinstance(rev, str) and rev.strip():
                        review_path = rev.strip()
                    elif isinstance(ap.get("reviews"), list) and ap["reviews"]:
                        last_rev = ap["reviews"][-1]
                        if isinstance(last_rev, str) and last_rev.strip():
                            review_path = last_rev.strip()
            except (OSError, sqlite3.Error):
                pass
    must_fix = autopilot_mod.read_review_must_fix_items(sr, review_path)
    return {
        "auto_rework": bool(auto_rework),
        "hitl_id": item["id"],
        "run_id": run_id,
        "requested_by": by,
        "answer_text": (text or "").strip(),
        "review_path": review_path,
        "must_fix": must_fix,
    }


def _persist_run_rework_requested(sr: Path, run_id: str | None, rework_payload: dict) -> bool:
    """Persist structured `rework_requested` on the run row when auto-rework is enabled."""
    if not run_id or not rework_payload.get("auto_rework"):
        return False
    db_path = autopilot_mod.default_db_path(sr)
    if not db_path.is_file():
        return False
    try:
        store = autopilot_mod.RunStore(db_path)
        row = store.get_run(str(run_id))
        if row is None or row.get("status") not in ("ready", "done"):
            return False
        sa = dict(row.get("start_args") or {})
        ap = dict(sa.get("autopilot") or {})
        ap["rework_requested"] = rework_payload
        sa["autopilot"] = ap
        return bool(store.set_fields_if_custody_not(
            str(run_id),
            row["status"],
            ("abandoned", "releasing", "released", "stopped"),
            start_args=sa,
        ))
    except (OSError, sqlite3.Error):
        return False


_BATCH_HIGH_RISKS = frozenset({"high", "critical", "irreversible", "destructive"})
_BATCH_MANUAL_NEED_KINDS = frozenset({"permission", "access"})
_BATCH_AUDIT_FILENAME = "batch-recommend-audit.jsonl"


def _append_batch_recommend_audit(sr: Path, entry: dict) -> Path:
    """Append one structured audit JSONL line under `<state-root>/hitl/` (0600, O_NOFOLLOW, regular single-link)."""
    hdir = hitl_items.hitl_dir(sr)
    if hdir.is_symlink():
        raise hitl_items.HitlError(f"{hdir}: refusing to write under symlink", "security")
    hdir.mkdir(parents=True, exist_ok=True)
    os.chmod(hdir, 0o700)
    audit_path = hdir / _BATCH_AUDIT_FILENAME
    if audit_path.is_symlink():
        raise hitl_items.HitlError(f"{audit_path}: refusing to write symlink", "security")
    fd = os.open(
        str(audit_path),
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        os.close(fd)
        raise hitl_items.HitlError(f"{audit_path}: refusing non-regular or hardlinked audit log", "security")
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return audit_path


def _load_batch_context(sr: Path, db_arg: str | None, *, warnings: list[str] | None = None) -> tuple[dict[str, dict], dict[str, dict]]:
    """Best-effort read-only load of runs and work items for scope resolution."""
    runs_by_id: dict[str, dict] = {}
    db_path = autopilot_mod.default_db_path(sr)
    if db_path.is_file():
        try:
            store = autopilot_mod.RunStore(db_path, read_only=True)
            for row in store.list_runs(limit=autopilot_mod.BIG):
                runs_by_id[str(row["run_id"])] = row
        except (OSError, sqlite3.Error) as exc:
            if warnings is not None:
                warnings.append(f"failed to read run store for batch-recommend: {exc}")
    wi_by_ref: dict[str, dict] = {}
    try:
        db_client = data_mod.Data(db_arg, no_sync=True)
        for rec in db_client.q(kind="work_item", limit=0) or []:
            if not isinstance(rec, dict):
                continue
            for key in (rec.get("id"), rec.get("alias"), rec.get("number"), rec.get("full_number")):
                if isinstance(key, str) and key:
                    wi_by_ref[key] = rec
    except data_mod.DataError as exc:
        no_store = exc.code == "uninitialized" or (
            db_arg is None and exc.code == "usage" and "no loome install found" in str(exc)
        )
        if not no_store and warnings is not None:
            warnings.append(f"failed to read work items for batch-recommend: {exc}")
    return runs_by_id, wi_by_ref


def _derive_hitl_scope(
    item: dict,
    runs_by_id: dict[str, dict],
    wi_by_ref: dict[str, dict],
) -> tuple[str, set[str], str | None, list[str]]:
    """Deterministically derive `(scope, scope_aliases_lower, work_item_ref, repos)` from structured fields."""
    origin = item.get("origin") or {}
    binding = item.get("binding") or {}
    run_id = binding.get("run_id") or origin.get("run_id")
    run_row = runs_by_id.get(str(run_id)) if run_id else None
    run_ap = ((run_row or {}).get("start_args") or {}).get("autopilot") or {}
    if not isinstance(run_ap, dict):
        run_ap = {}

    wi_ref = (
        binding.get("work_item_id")
        or origin.get("work_item")
        or (origin.get("ref") if origin.get("record_kind") == "work_item" else None)
        or (run_row.get("work_item_ref") if run_row else None)
    )
    wi_rec = wi_by_ref.get(str(wi_ref)) if wi_ref else None
    wi_data = (wi_rec.get("data") or {}) if isinstance(wi_rec, dict) else {}

    repos: list[str] = []

    def _add_repo(val, *, is_path: bool = False) -> None:
        if not isinstance(val, str) or not val.strip():
            return
        raw = val.strip()
        if is_path:
            name = Path(raw).name if "/" in raw else raw
        else:
            parsed_repo, _branch = work_items.store_model.parse_repo_ref(raw)
            name = Path(parsed_repo).name if "/" in parsed_repo else parsed_repo
        if name and name not in repos:
            repos.append(name)

    for src in (wi_data.get("repos"), (run_ap.get("item") or {}).get("repos"), origin.get("repos")):
        if isinstance(src, list):
            for r in src:
                _add_repo(r)
    if isinstance(run_ap.get("repos"), list):
        for entry in run_ap["repos"]:
            if isinstance(entry, dict):
                if entry.get("name"):
                    _add_repo(entry.get("name"))
                elif entry.get("repo"):
                    _add_repo(entry.get("repo"), is_path=True)
    _add_repo(origin.get("repo"))
    target_repo = origin.get("target_repo")
    if isinstance(target_repo, str) and target_repo.strip():
        for part in target_repo.split("+"):
            part_s = part.strip()
            if part_s and part_s.lower() != "unscoped":
                _add_repo(part_s)
    if not repos and run_ap.get("repo"):
        _add_repo(run_ap["repo"], is_path=True)

    aliases: set[str] = set()
    explicit_scope = item.get("scope")
    if isinstance(explicit_scope, str) and explicit_scope.strip():
        sc = explicit_scope.strip()
        aliases.add(sc.lower())
        return sc, aliases, str(wi_ref) if wi_ref else None, repos

    wi_project = wi_data.get("project") if isinstance(wi_data.get("project"), str) else None
    wi_lane = wi_data.get("lane") if isinstance(wi_data.get("lane"), str) else None
    repos_set = {r.lower() for r in repos}
    if (
        (wi_project and wi_project.lower() == "loome")
        or (wi_lane and wi_lane.lower() == "harness")
        or (repos_set and repos_set <= {"loome"})
        or ("loome" in repos_set and repos_set <= {"loome", "loome-workspace"})
    ):
        scope = "loome"
    elif repos_set == {"loome-workspace"}:
        scope = "loome-workspace"
    else:
        # Walk parent chain to root epic work_item if present.
        root_epic = None
        cur = wi_rec
        seen: set[str] = set()
        while isinstance(cur, dict) and cur.get("id") and cur["id"] not in seen:
            seen.add(cur["id"])
            parent_id = (cur.get("data") or {}).get("parent")
            if not parent_id:
                break
            nxt = wi_by_ref.get(str(parent_id))
            if nxt is None:
                break
            cur = nxt
            if (cur.get("data") or {}).get("type") == "epic" or not (cur.get("data") or {}).get("parent"):
                root_epic = cur
        if root_epic is not None:
            rd = root_epic.get("data") or {}
            scope = str(root_epic.get("alias") or root_epic.get("number") or rd.get("title") or root_epic["id"])
            for k in (root_epic.get("id"), root_epic.get("alias"), root_epic.get("number"), rd.get("title")):
                if isinstance(k, str) and k.strip():
                    aliases.add(k.strip().lower())
        elif repos:
            non_loome = [r for r in repos if r.lower() not in ("loome", "loome-workspace")]
            scope = non_loome[0] if non_loome else repos[0]
        elif wi_project:
            scope = wi_project
        else:
            scope = "unscoped"

    scope_l = scope.lower()
    aliases.add(scope_l)
    for r in repos:
        rl = r.lower()
        # Do not attach `loome` alias to a non-loome item, or `loome-workspace` alias to a `loome` item.
        if rl == "loome" and scope_l != "loome":
            continue
        if rl == "loome-workspace" and scope_l == "loome":
            continue
        aliases.add(rl)
    if wi_project:
        proj_l = wi_project.lower()
        # Do not leak workspace project aliases onto loome/loome-workspace harness items.
        if scope_l not in ("loome", "loome-workspace") or proj_l == scope_l:
            aliases.add(proj_l)
    return scope, aliases, str(wi_ref) if wi_ref else None, repos


def _evaluate_batch_recommend_item(sr: Path, item: dict) -> tuple[bool, str | None, dict | None]:
    """Strict structural safety guard for `hitl batch-recommend` (zero regex on free-text prose).

    Returns `(eligible, block_reason, plan)`.
    Refuses: `hard_gate`, `explicit_review`/`human_review_required`, `failure_escalation`,
    `acceptance_release` (H4), destructive choices (e.g. `save and remove`), structured
    irreversible/destructive/permission/access markers, explicit `batch_eligible=False`,
    external chat replies, missing/invalid `recommended`, or insufficient/unstructured context.
    """
    origin = item.get("origin") or {}
    if (
        item.get("hard_gate") is True
        or item.get("admission_class") == "hard_gate"
        or item.get("gate") == "GATE"
        or bool(origin.get("post_merge_sha"))
    ):
        return False, "hard_gate", None

    if item.get("batch_eligible") is False:
        reason = str(item.get("batch_block_reason") or "batch_ineligible").strip() or "batch_ineligible"
        return False, reason, None

    if (
        item.get("irreversible") is True
        or item.get("destructive") is True
        or origin.get("irreversible") is True
        or origin.get("destructive") is True
        or str(item.get("risk_tier") or "").lower() in _BATCH_HIGH_RISKS
        or str(item.get("risk") or "").lower() in _BATCH_HIGH_RISKS
    ):
        return False, "irreversible", None

    if acceptance.is_h4_item(item) or item.get("hitl_type") == "acceptance_release":
        return False, "acceptance_requires_human", None

    is_telemetry_cluster = origin.get("kind") == "record" and origin.get("record_kind") == "telemetry_cluster"
    if (not is_telemetry_cluster) and (
        item.get("human_review_required") is True or item.get("admission_class") == "explicit_review"
    ):
        return False, "human_review_required", None

    if origin.get("purpose") == "failure_escalation":
        return False, "failure_escalation", None

    if origin.get("kind") == hitl_items.ORIGIN_CHAT:
        return False, "external_outbound_reply", None

    if item.get("context_sufficient") is False or (item.get("context_audit") or {}).get("sufficient") is False:
        return False, "insufficient_context", None
    if not str(item.get("title") or "").strip():
        return False, "insufficient_context", None

    outcome = item.get("outcome") if isinstance(item.get("outcome"), dict) else None
    needs = list((outcome or {}).get("needs") or [])
    questions = list(item.get("questions") or [])
    for entry in (*needs, *questions):
        if not isinstance(entry, dict):
            continue
        if (
            entry.get("irreversible") is True
            or entry.get("destructive") is True
            or entry.get("hard_gate") is True
            or str(entry.get("risk") or "").lower() in _BATCH_HIGH_RISKS
        ):
            return False, "irreversible", None
        if str(entry.get("kind") or "").lower() in _BATCH_MANUAL_NEED_KINDS:
            return False, "irreversible_permission_or_access", None

    rec_choice = item.get("recommended")
    if not isinstance(rec_choice, str) or not rec_choice.strip():
        return False, "missing_recommended", None
    rec_choice = rec_choice.strip()
    if rec_choice == autopilot_mod.SAVE_AND_REMOVE:
        return False, "irreversible", None
    choices = list(item.get("choices") or [])
    if choices and rec_choice not in choices:
        return False, "invalid_recommended", None

    payload = item.get("payload") if isinstance(item.get("payload"), dict) else None
    choice_effects = (payload or {}).get("choice_effects")
    if isinstance(choice_effects, dict):
        eff = choice_effects.get(rec_choice)
        if isinstance(eff, dict) and eff.get("reversible") is False:
            return False, "irreversible", None

    if origin.get("kind") == "record" and origin.get("record_kind") == "work_item":
        if rec_choice not in work_items.DECISIONS:
            return False, "invalid_recommended", None
        if rec_choice in ("decline", "duplicate"):
            return False, "irreversible", None
        if (payload or {}).get("questions_open") is True or bool((payload or {}).get("questions")):
            return False, "unhandled_questions", None
        blocked = origin.get("blocked")
        if isinstance(blocked, dict) and rec_choice in blocked:
            return False, f"decision_blocked:{blocked[rec_choice]}", None
        inputs = origin.get("inputs")
        if isinstance(inputs, dict) and inputs.get(rec_choice):
            req = inputs[rec_choice]
            req_list = [str(x) for x in req] if isinstance(req, (list, tuple, set)) else [str(req)]
            return False, f"missing_inputs:{','.join(req_list)}", None
        return True, None, {"kind": "work_item", "choice": rec_choice, "answers": []}

    if origin.get("kind") == "record" and origin.get("record_kind") == "telemetry_cluster":
        if rec_choice not in ("accept", "decline"):
            return False, "invalid_recommended", None
        return True, None, {"kind": "telemetry_cluster", "choice": rec_choice, "answers": []}

    if item.get("gate") == "H6":
        if rec_choice != run_outcome.ANSWER_AND_CONTINUE:
            return False, "h6_manual_action", None
        if outcome is None or outcome.get("structured") is not True or not needs:
            return False, "insufficient_context", None
        pairs: list[str] = []
        structured_answers: list[dict[str, str]] = []
        for need in needs:
            if not isinstance(need, dict) or not need.get("id"):
                return False, "insufficient_context", None
            n_rec = need.get("recommended")
            if not isinstance(n_rec, str) or not n_rec.strip():
                return False, "missing_recommended", None
            n_rec = n_rec.strip()
            opts = list(need.get("options") or [])
            if opts and n_rec not in opts:
                return False, "invalid_recommended", None
            pairs.append(f"{need['id']}={n_rec}")
            structured_answers.append({"id": str(need["id"]), "answer": n_rec})
        try:
            autopilot_mod.check_answerable(sr, item)
        except (hitl_items.HitlError, autopilot_mod.AutopilotError):
            return False, "run_not_answerable", None
        return True, None, {
            "kind": "h6_needs",
            "choice": rec_choice,
            "pairs": pairs,
            "answers": structured_answers,
        }

    # Fail closed for any remaining unhandled item kinds at this write boundary.
    if origin.get("kind") == hitl_items.ORIGIN_RECORD:
        return False, "unsupported_record_kind", None
    if origin.get("kind") == hitl_items.ORIGIN_RUN:
        return False, "unsupported_run_item", None
    if needs or questions:
        return False, "unhandled_questions", None
    if origin.get("kind") in hitl_items.EMPTY_ORIGIN_KINDS and choices == ["noted"] and rec_choice == "noted":
        return True, None, {"kind": "generic", "choice": rec_choice, "answers": []}
    return False, "unsupported_item_type", None


def _run_hitl_batch_recommend(a, sr: Path, ctx: dict, *, warnings: list[str] | None = None) -> dict:
    """`delivery.py hitl batch-recommend`: safe preview or per-item CAS apply with audit trail."""
    apply_mode = bool(getattr(a, "apply", False)) and not bool(getattr(a, "dry_run", False))
    by = (getattr(a, "by", None) or "").strip()
    if apply_mode and not by:
        raise hitl_items.HitlError("batch-recommend --apply requires --by", "usage")
    limit = getattr(a, "limit", None)
    if limit is not None and limit < 1:
        raise hitl_items.HitlError("--limit must be a positive integer", "usage")
    scope_filter = (getattr(a, "scope", None) or "").strip() or None
    scope_filter_low = scope_filter.lower() if scope_filter else None

    runs_by_id, wi_by_ref = _load_batch_context(sr, getattr(a, "db", None), warnings=warnings)
    open_items = hitl_items.list_items(sr, status="open", include_notices=False)

    candidates: list[dict] = []
    skipped: list[dict] = []
    scanned = 0
    for item in open_items:
        scope, aliases, wi_ref, repos = _derive_hitl_scope(item, runs_by_id, wi_by_ref)
        if scope_filter_low is not None and scope_filter_low not in aliases:
            continue
        scanned += 1
        eligible, block_reason, plan = _evaluate_batch_recommend_item(sr, item)
        base_entry = {
            "id": item["id"],
            "title": item.get("title"),
            "scope": scope,
            "work_item_ref": wi_ref,
            "repos": repos,
            "gate": item.get("gate"),
            "recommended": item.get("recommended"),
        }
        if not eligible or plan is None:
            skipped.append({
                **base_entry,
                "reason": block_reason or "manual_review_required",
                "manual_review_required": True,
            })
            continue
        candidates.append({
            **base_entry,
            "expected_updated_at": item.get("updated_at"),
            "choice": plan["choice"],
            "answers": plan["answers"],
            "_plan": plan,
        })

    total_eligible = len(candidates)
    truncated = False
    if limit is not None and len(candidates) > limit:
        candidates = candidates[:limit]
        truncated = True

    def _public_cand(c: dict) -> dict:
        return {k: v for k, v in c.items() if k != "_plan"}

    scope_flag = f" --scope {shlex.quote(scope_filter)}" if scope_filter else ""
    next_cmd = f"python3 -B ~/.loome/core/delivery-workflow/delivery.py hitl batch-recommend{scope_flag} --apply --by <user>"
    if not apply_mode:
        return {
            "dry_run": True,
            "scope": scope_filter,
            "batch_id": None,
            "audit_log": None,
            "truncated": truncated,
            "skipped_label": "skipped (manual review required)",
            "candidates": [_public_cand(c) for c in candidates],
            "applied": [],
            "skipped": skipped,
            "conflicts": [],
            "errors": [],
            "counts": {
                "scanned": scanned,
                "eligible": total_eligible,
                "selected": len(candidates),
                "applied": 0,
                "skipped": len(skipped),
                "conflicts": 0,
                "errors": 0,
            },
            "next_command": next_cmd if candidates else None,
        }

    batch_id = f"br-{hashlib.sha256(f'{dt.datetime.now(dt.timezone.utc).isoformat()}:{os.getpid()}:{by}'.encode()).hexdigest()[:10]}"
    applied: list[dict] = []
    conflicts: list[dict] = []
    errors: list[dict] = []
    audit_path: Path | None = None

    for cand in candidates:
        cid = cand["id"]
        expected_updated_at = cand["expected_updated_at"]
        now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            cur = hitl_items.get(sr, cid)
        except hitl_items.HitlError as exc:
            redacted_err = hitl_items.redact(str(exc), 500)
            errors.append({"id": cid, "error": redacted_err, "code": exc.code})
            audit_path = _append_batch_recommend_audit(sr, {
                "batch_id": batch_id, "at": now_iso, "by": by, "scope": cand["scope"],
                "item_id": cid, "work_item_ref": cand["work_item_ref"],
                "expected_updated_at": expected_updated_at, "status": "error", "error": redacted_err,
            })
            continue

        # Per-item CAS verification before applying
        if (
            cur.get("status") != "open"
            or cur.get("updated_at") != expected_updated_at
            or cur.get("recommended") != cand["recommended"]
        ):
            conflict_rec = {
                "id": cid,
                "title": cand["title"],
                "reason": "cas_conflict",
                "expected_updated_at": expected_updated_at,
                "actual_updated_at": cur.get("updated_at"),
                "actual_status": cur.get("status"),
            }
            conflicts.append(conflict_rec)
            audit_path = _append_batch_recommend_audit(sr, {
                "batch_id": batch_id, "at": now_iso, "by": by, "scope": cand["scope"],
                "item_id": cid, "work_item_ref": cand["work_item_ref"],
                "expected_updated_at": expected_updated_at, "actual_updated_at": cur.get("updated_at"),
                "actual_status": cur.get("status"), "status": "cas_conflict",
            })
            continue

        # Re-run safety guard on fresh item (defense in depth)
        still_ok, block_reason, fresh_plan = _evaluate_batch_recommend_item(sr, cur)
        if not still_ok or fresh_plan is None:
            skipped.append({
                "id": cid, "title": cur.get("title"), "scope": cand["scope"],
                "work_item_ref": cand["work_item_ref"], "repos": cand["repos"],
                "gate": cur.get("gate"), "recommended": cur.get("recommended"),
                "reason": block_reason or "manual_review_required", "manual_review_required": True,
            })
            audit_path = _append_batch_recommend_audit(sr, {
                "batch_id": batch_id, "at": now_iso, "by": by, "scope": cand["scope"],
                "item_id": cid, "work_item_ref": cand["work_item_ref"],
                "expected_updated_at": expected_updated_at, "status": "skipped", "reason": block_reason,
            })
            continue

        batch_audit_meta = {
            "batch_id": batch_id,
            "by": by,
            "at": now_iso,
            "scope": cand["scope"],
            "expected_updated_at": expected_updated_at,
        }
        try:
            kind = fresh_plan["kind"]
            if kind == "work_item":
                sub_a = SimpleNamespace(
                    item_id=cid, choice=fresh_plan["choice"], priority=None, reason=None,
                    text=None, rules=None, by=by, confirm=False, db=getattr(a, "db", None),
                )
                hitl_answer_intake(
                    sub_a, cfg.load(a.config), data_mod.Data(a.db), sr, ctx,
                    extra_meta={"batch_recommend": batch_audit_meta},
                )
            elif kind == "telemetry_cluster":
                sub_a = SimpleNamespace(
                    item_id=cid, choice=fresh_plan["choice"], priority=None, reason=None,
                    text=None, rules=None, by=by, confirm=False, db=getattr(a, "db", None),
                )
                hitl_answer_telemetry_cluster(
                    sub_a, cfg.load(a.config), data_mod.Data(a.db), sr, ctx,
                    extra_meta={"batch_recommend": batch_audit_meta},
                )
            elif kind == "h6_needs":
                meta = run_outcome.check_answers(cur, fresh_plan["choice"], fresh_plan["pairs"], None) or {}
                meta = {**meta, "batch_recommend": batch_audit_meta}
                hitl_items.answer(sr, cid, fresh_plan["choice"], text=None, by=by, confirmed=False, meta=meta, **ctx)
            else:
                meta = {"batch_recommend": batch_audit_meta}
                hitl_items.answer(sr, cid, fresh_plan["choice"], text=None, by=by, confirmed=False, meta=meta, **ctx)
        except hitl_items.HitlError as exc:
            if exc.code == "conflict":
                conflicts.append({
                    "id": cid,
                    "title": cand["title"],
                    "reason": "cas_conflict",
                    "expected_updated_at": expected_updated_at,
                    "detail": hitl_items.redact(str(exc), 500),
                })
                audit_path = _append_batch_recommend_audit(sr, {
                    "batch_id": batch_id, "at": now_iso, "by": by, "scope": cand["scope"],
                    "item_id": cid, "work_item_ref": cand["work_item_ref"],
                    "expected_updated_at": expected_updated_at, "applied_choice": fresh_plan["choice"],
                    "status": "cas_conflict", "detail": hitl_items.redact(str(exc), 500),
                })
                continue
            redacted_err = hitl_items.redact(str(exc), 500)
            errors.append({"id": cid, "error": redacted_err, "code": exc.code})
            audit_path = _append_batch_recommend_audit(sr, {
                "batch_id": batch_id, "at": now_iso, "by": by, "scope": cand["scope"],
                "item_id": cid, "work_item_ref": cand["work_item_ref"],
                "expected_updated_at": expected_updated_at, "applied_choice": fresh_plan["choice"],
                "status": "error", "error": redacted_err,
            })
            continue
        except Exception as exc:  # noqa: BLE001 - isolate per-item failure
            err_code = getattr(exc, "code", type(exc).__name__)
            redacted_err = hitl_items.redact(str(exc), 500)
            errors.append({"id": cid, "error": redacted_err, "code": err_code})
            audit_path = _append_batch_recommend_audit(sr, {
                "batch_id": batch_id, "at": now_iso, "by": by, "scope": cand["scope"],
                "item_id": cid, "work_item_ref": cand["work_item_ref"],
                "expected_updated_at": expected_updated_at, "applied_choice": fresh_plan["choice"],
                "status": "error", "error": redacted_err,
            })
            continue

        audit_path = _append_batch_recommend_audit(sr, {
            "batch_id": batch_id,
            "at": now_iso,
            "by": by,
            "scope": cand["scope"],
            "item_id": cid,
            "work_item_ref": cand["work_item_ref"],
            "expected_updated_at": expected_updated_at,
            "applied_choice": fresh_plan["choice"],
            "answers": fresh_plan["answers"],
            "status": "applied",
        })
        applied.append({
            "id": cid,
            "title": cand["title"],
            "scope": cand["scope"],
            "work_item_ref": cand["work_item_ref"],
            "choice": fresh_plan["choice"],
            "answers": fresh_plan["answers"],
        })

    result = {
        "dry_run": False,
        "scope": scope_filter,
        "batch_id": batch_id,
        "audit_log": str(audit_path) if audit_path is not None else None,
        "truncated": truncated,
        "skipped_label": "skipped (manual review required)",
        "candidates": [_public_cand(c) for c in candidates],
        "applied": applied,
        "skipped": skipped,
        "conflicts": conflicts,
        "errors": errors,
        "counts": {
            "scanned": scanned,
            "eligible": total_eligible,
            "selected": len(candidates),
            "applied": len(applied),
            "skipped": len(skipped),
            "conflicts": len(conflicts),
            "errors": len(errors),
        },
        "next_command": None,
    }
    if conflicts or errors:
        code = "partial_conflict" if (conflicts or applied) else "batch_error"
        raise hitl_items.HitlError(
            f"batch-recommend completed with {len(applied)} applied, {len(conflicts)} conflict(s), {len(errors)} error(s)",
            code,
            extra=result,
        )
    return result


def run_wait(a):
    """`wait register|list|show|cancel|resolve|ingest|poll|timers`: ExternalWait management CLI."""
    sr = cfg.state_root()
    if sr is None:
        raise ValueError("no state root found (set LOOME_STATE_ROOT or install loome)")
    store = RunStore(default_db_path(sr))
    if a.wcmd == "register":
        match_spec = None
        if a.match_spec:
            match_spec = json.loads(a.match_spec)
            if not isinstance(match_spec, dict):
                raise ValueError("--match-spec must be a JSON object")
        return external_wait_mod.register_wait(
            store,
            owner_kind=a.owner_kind,
            owner_id=a.owner_id,
            channel=a.channel,
            target_ref=a.target,
            run_id=a.run_id,
            work_item_ref=a.work_item,
            group_id=a.group_id,
            fan_in_mode=a.fan_in,
            correlation_token=a.token,
            match_spec=match_spec,
            trust_zone=a.trust_zone,
            nudge_after_sec=a.nudge_after,
            deadline_after_sec=a.deadline_after,
            deadline_action=a.deadline_action,
            suspend_run=not a.no_suspend,
            state_root=sr,
        )
    if a.wcmd == "list":
        waits = store.list_external_waits(
            status=a.status,
            channel=a.channel,
            owner_kind=a.owner_kind,
            owner_id=a.owner_id,
            group_id=a.group_id,
            limit=a.limit,
        )
        return {"waits": waits, "count": len(waits)}
    if a.wcmd == "show":
        w = store.get_external_wait(a.wait_id)
        if w is None:
            raise ValueError(f"unknown external wait: {a.wait_id}")
        events = store.list_external_events(matched_wait_id=a.wait_id, limit=50)
        return {"wait": w, "events": events}
    if a.wcmd == "cancel":
        ok = external_wait_mod.cancel_wait(store, a.wait_id, reason=a.reason, state_root=sr)
        return {"ok": ok, "wait_id": a.wait_id}
    if a.wcmd == "resolve":
        return external_wait_mod.resolve_wait_manual(
            store, a.wait_id, summary=a.summary, actor=a.actor, state_root=sr
        )
    if a.wcmd == "ingest":
        return external_wait_mod.ingest_event(
            store,
            channel=a.channel,
            source_ref=a.source_ref,
            actor=a.actor,
            event_type=a.event_type,
            payload=a.payload,
            correlation_token=a.token,
            idempotency_key=a.idempotency_key,
            wait_id=a.wait_id,
            state_root=sr,
            llm_judge=external_wait_mod.default_llm_judge(sr),
        )
    if a.wcmd == "poll":
        explicit_cfg = getattr(a, "config", None)
        proj_root: Path | None = None
        if not explicit_cfg:
            try:
                loaded_cfg = cfg.load(explicit=None)
                if loaded_cfg.path is not None:
                    explicit_cfg = str(loaded_cfg.path)
                proj_root = loaded_cfg.root
            except cfg.ConfigError:
                pass
        plugin_roots, plugin_layers, _ = autopilot_mod._plugin_roots_and_layers(
            sr, project_root=proj_root, project_config=explicit_cfg
        )
        return external_wait_mod.poll_adapters(
            store,
            channel=a.channel,
            plugin_roots=plugin_roots,
            plugin_layers=plugin_layers,
            state_root=sr,
            llm_judge=external_wait_mod.default_llm_judge(sr),
        )
    if a.wcmd == "timers":
        return external_wait_mod.check_timers(store, state_root=sr)
    raise ValueError(f"unknown wait subcommand: {a.wcmd!r}")


def run_hitl(a, *, warnings: list[str] | None = None):
    """`hitl list|flush|show|answer|sweep|batch-recommend`: the private HITL item store (core/handoff/hitl.py)."""
    sr = cfg.state_root()
    if sr is None:
        raise hitl_items.HitlError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
    ctx = _hitl_ctx(a)
    if a.hitlcmd == "batch-recommend":
        return _run_hitl_batch_recommend(a, sr, ctx, warnings=warnings)
    if a.hitlcmd == "show":
        return hitl_items.get(sr, a.item_id)
    if a.hitlcmd == "answer":
        if getattr(a, "group", False):
            if not (getattr(a, "by", None) or "").strip():
                raise hitl_items.HitlError("--by must be a non-empty string", "usage")
            if getattr(a, "answer", None):
                raise hitl_items.HitlError("--answer cannot be used with --group", "usage")
            open_items = hitl_items.list_items(sr, status="open")
            groups = _load_h4_groups(sr, getattr(a, "db", None), open_items, strict=True)
            grp = acceptance.find_h4_group(groups, a.item_id)
            if grp is None:
                raise hitl_items.HitlError(f"no open H4 acceptance group found for {a.item_id!r}", "not_found")
            for child in grp["items"]:
                choices = list(child.get("choices") or [])
                if not choices or a.choice not in choices:
                    raise hitl_items.HitlError(
                        f"invalid choice {a.choice!r} for {child['item_id']}; expected: {', '.join(choices) or 'none'}",
                        "usage",
                    )
            answered: list[dict] = []
            superseded_closed: list[str] = []
            errors: list[dict] = []
            auto_rework = not bool(getattr(a, "no_auto_rework", False))
            choice_norm = (a.choice or "").strip()
            for child in grp["items"]:
                cid = child["item_id"]
                try:
                    child_item = hitl_items.get(sr, cid)
                    child_meta = None
                    rw_payload = None
                    if (
                        choice_norm == "rework"
                        and acceptance.is_h4_item(child_item)
                        and not (child_item.get("origin") or {}).get("post_merge_sha")
                        and child_item.get("status") == "open"
                    ):
                        rw_payload = _build_h4_rework_payload(
                            sr, child_item, text=a.text, by=a.by, auto_rework=auto_rework,
                        )
                        child_meta = {"rework_requested": rw_payload}
                    res = hitl_items.answer(
                        sr, cid, a.choice, text=a.text, by=a.by, confirmed=a.confirm, meta=child_meta, **ctx
                    )
                    if rw_payload is not None:
                        _persist_run_rework_requested(sr, rw_payload.get("run_id"), rw_payload)
                        res["rework_requested"] = rw_payload
                    answered.append({"id": cid, "work_item_ref": child.get("work_item_ref"), "result": res})
                    if choice_norm in ("accept", "rework") and child.get("superseded_ids"):
                        superseded_closed.extend(_close_superseded_h4(sr, child.get("superseded_ids") or [], a.by))
                except hitl_items.HitlError as exc:
                    errors.append({
                        "id": cid,
                        "work_item_ref": child.get("work_item_ref"),
                        "error": str(exc),
                        "code": exc.code,
                    })
            if errors:
                raise hitl_items.HitlError(
                    f"{len(errors)} of {len(grp['items'])} group item(s) failed: {errors[0]['error']}",
                    errors[0].get("code") or "conflict",
                    extra={
                        "group_key": grp["group_key"],
                        "root_work_item": grp["root_work_item"],
                        "choice": a.choice,
                        "answered": answered,
                        "superseded_closed": superseded_closed,
                        "errors": errors,
                    },
                )
            return {
                "group_key": grp["group_key"],
                "root_work_item": grp["root_work_item"],
                "choice": a.choice,
                "answered": answered,
                "superseded_closed": superseded_closed,
                "errors": [],
            }
        item = hitl_items.get(sr, a.item_id)
        origin = item.get("origin") or {}
        meta = run_outcome.check_answers(item, a.choice, a.answer, a.text)
        if origin.get("kind") == "record" and origin.get("record_kind") == "work_item":
            return hitl_answer_intake(a, cfg.load(a.config), data_mod.Data(a.db), sr, ctx)
        if origin.get("kind") == "record" and origin.get("record_kind") == "telemetry_cluster":
            return hitl_answer_telemetry_cluster(a, cfg.load(a.config), data_mod.Data(a.db), sr, ctx)
        if a.choice == run_outcome.ANSWER_AND_CONTINUE and item.get("gate") == "H6" and item.get("status") == "open":
            autopilot_mod.check_answerable(sr, item)
        superseded_for_child: list[str] = []
        choice_norm = (a.choice or "").strip()
        rw_payload: dict | None = None
        if choice_norm in ("accept", "rework") and acceptance.is_h4_item(item) and item.get("status") == "open":
            open_items = hitl_items.list_items(sr, status="open")
            groups = _load_h4_groups(sr, getattr(a, "db", None), open_items, strict=True)
            for grp in groups:
                for child in grp["items"]:
                    if child["item_id"] == item["id"]:
                        superseded_for_child = list(child.get("superseded_ids") or [])
            if choice_norm == "rework" and not (item.get("origin") or {}).get("post_merge_sha"):
                rw_payload = _build_h4_rework_payload(
                    sr, item, text=a.text, by=a.by,
                    auto_rework=not bool(getattr(a, "no_auto_rework", False)),
                )
                meta = {**(meta or {}), "rework_requested": rw_payload}
        result = hitl_items.answer(
            sr, a.item_id, a.choice, text=a.text, by=a.by, confirmed=a.confirm, meta=meta, **ctx)
        if rw_payload is not None:
            _persist_run_rework_requested(sr, rw_payload.get("run_id"), rw_payload)
            result["rework_requested"] = rw_payload
        if superseded_for_child:
            result["superseded_closed"] = _close_superseded_h4(sr, superseded_for_child, a.by)
        if origin.get("kind") == "external_wait" and origin.get("wait_id"):
            store = RunStore(default_db_path(sr))
            result["external_wait"] = external_wait_mod.handle_hitl_answer(
                store,
                origin["wait_id"],
                a.choice,
                text=a.text or "",
                by=a.by,
                state_root=sr,
            )
        return result
    if a.hitlcmd == "flush":
        return {"flushed": hitl_items.flush(sr, **ctx)}
    if a.hitlcmd == "sweep":
        include_notices = a.notices or (not a.notices and not a.stale_runs)
        run_status = None
        if a.stale_runs:
            db_path = autopilot_mod.default_db_path(sr)
            if db_path.is_file():
                store = autopilot_mod.RunStore(db_path, read_only=True)
                run_status = lambda rid: (store.get_run(rid) or {}).get("status")
        return hitl_items.sweep(
            sr, older_than_days=a.older_than_days, notices=include_notices,
            stale_runs=bool(a.stale_runs), apply=bool(a.apply), by=a.by, run_status=run_status,
        )
    items = hitl_items.list_items(sr, status=None if a.all else "open")
    notices = [i for i in items if hitl_items.is_notice(i)]
    human_only = [i for i in items if not hitl_items.is_notice(i)]
    shown = items if getattr(a, "include_notices", False) else human_only
    h4_groups = _load_h4_groups(
        sr, getattr(a, "db", None), [i for i in items if i.get("status") == "open"],
        strict=False, warnings=warnings,
    )
    if getattr(a, "grouped", False) and h4_groups:
        superseded = {sid for g in h4_groups for sid in g.get("superseded_ids") or ()}
        shown = [i for i in shown if i["id"] not in superseded]
    ops_recovery = hitl_items.list_ops_recovery(sr, status=None if a.all else "open")
    summarize = lambda i: {
        "id": i["id"], "status": i["status"], "hitl_type": i["hitl_type"], "title": i["title"],
        "choices": i["choices"], "recommended": i["recommended"], "deadline": i["deadline"],
        "urgency": i["urgency"], "origin": _origin_summary(i.get("origin") or {}),
        **({"admission_class": i["admission_class"]} if i.get("admission_class") else {}),
        **({"binding": i["binding"]} if i.get("binding") else {}),
    }
    return {
        "items": [summarize(i) for i in shown],
        "notices": [summarize(i) for i in notices],
        "h4_groups": h4_groups,
        "ops_recovery": ops_recovery,
        "counts": {
            "hitl_open": sum(1 for i in human_only if i.get("status") == "open"),
            "notices_open": sum(1 for i in notices if i.get("status") == "open"),
            "ops_recovery_open": sum(1 for r in ops_recovery if r.get("status") == "open"),
        },
    }


def _deadline(seconds: int, what: str):
    """Wall-clock limit for a slow call (a sync that shells out to git): SIGALRM on the main thread."""
    import contextlib
    import signal

    @contextlib.contextmanager
    def guard():
        def fire(_sig, _frm):
            raise TimeoutError(f"{what} timed out after {seconds}s")
        old = signal.signal(signal.SIGALRM, fire)
        signal.alarm(seconds)
        try:
            yield
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)
    return guard()


def _linked_requirement_branches_for(conf, db_conn, rec: dict | None,
                                     repo_names: list[str] | None = None) -> list[str]:
    raw = ((conf.delivery.get("branches") or {}).get("requirements") or {})
    req_map = raw if isinstance(raw, dict) else {}
    if not req_map or not isinstance(rec, dict):
        return []
    out_edges = (rec.get("links") or {}).get("out") or []
    req_keys: list[str] = []
    # Check self first (promoted work items carry their own legacy keys), then parent and linked work items.
    candidate_targets = [rec]
    parent_id = (rec.get("data") or {}).get("parent")
    if parent_id:
        try:
            candidate_targets.append(db_conn.get(parent_id))
        except data_mod.DataError:
            pass
    for edge in out_edges:
        if edge.get("rel") not in ("blocks_release", "warns_release", "blocks_completion", "relates", "derived_from", "depends_on"):
            continue
        try:
            target = db_conn.get(edge["dst"])
        except data_mod.DataError:
            continue
        if target.get("kind") == "work_item":
            candidate_targets.append(target)
    for target in candidate_targets:
        if target.get("kind") != "work_item":
            continue
        td = target.get("data") or {}
        for k in (target.get("alias"), target.get("number"), target.get("full_number"), *(td.get("legacy") or [])):
            if isinstance(k, str) and k in req_map and k not in req_keys:
                req_keys.append(k)
    branches: list[str] = []
    allowed_repos = {parse_repo_ref(r)[0] for r in repo_names if parse_repo_ref(r)[0]} if repo_names else None
    for rk in req_keys:
        for pat in req_map.get(rk) or []:
            if not isinstance(pat, str):
                continue
            head, sep, tail = pat.partition(":")
            if sep:
                if allowed_repos is not None and not any(fnmatch.fnmatchcase(r, head) for r in allowed_repos):
                    continue
                branch = tail
            else:
                branch = head
            if autopilot_mod.is_safe_branch_name(branch) and branch not in branches:
                branches.append(branch)
    return branches


def autopilot_hooks(a) -> dict:
    """The tick's intake and repository hooks, built from the global flags in `a`."""
    glob = [x for flag, v in (("--config", a.config), ("--db", a.db)) if v for x in (flag, v)]
    parts: dict = {}

    def project() -> dict:
        if not parts:
            conf = cfg.load(a.config)
            rules = _load_effective_rules(conf.rules_path)
            parts.update(conf=conf, q=work_items.WorkItems(data_mod.Data(a.db, no_sync=True), conf.project, rules, delivery_cfg=conf.delivery))
        return parts

    def _requirement_branches_map() -> dict[str, list[str]]:
        raw = ((project()["conf"].delivery.get("branches") or {}).get("requirements") or {})
        return raw if isinstance(raw, dict) else {}

    def _linked_requirement_branches(rec: dict | None, repo_names: list[str] | None = None) -> list[str]:
        p = project()
        return _linked_requirement_branches_for(p["conf"], p["q"].data, rec, repo_names)

    def repo_branches(repo_name: str, item: dict | None = None) -> list[str]:
        """Active requirement branches for `repo_name` plus explicit branches mentioned on `item`."""
        target_repo, _ = parse_repo_ref(repo_name)
        req_map = _requirement_branches_map()
        candidates: list[str] = []
        for patterns in req_map.values():
            if not isinstance(patterns, list):
                continue
            for pat in patterns:
                if not isinstance(pat, str):
                    continue
                head, sep, tail = pat.partition(":")
                if sep:
                    if not target_repo or not fnmatch.fnmatchcase(target_repo, head):
                        continue
                    branch = tail
                else:
                    branch = head
                if autopilot_mod.is_safe_branch_name(branch) and branch not in candidates:
                    candidates.append(branch)
        for b in autopilot_mod._extract_item_branches(item, candidates):
            if b not in candidates:
                candidates.append(b)
        for b in (item or {}).get("requirement_branches") or []:
            if autopilot_mod.is_safe_branch_name(b) and b not in candidates:
                candidates.append(b)
        return candidates

    def ready() -> list[dict]:
        p = project()
        try:
            with _deadline(60, "work-item sync"):
                work_item_sync.pull_if_stale(a.db)
        except Exception:  # noqa: BLE001
            pass
        out = []
        for b in p["q"].list(None, None, ready=True, auto_start=True):
            item, _rev = p["q"].load(b["id"])
            rec = p["q"].data.get(b["id"])
            repos = list(item.get("repos") or [])
            req_branches = _linked_requirement_branches(rec, repos or None)
            out.append({"id": b["id"], "alias": b.get("alias"), "title": b.get("title"),
                        "type": b.get("type"), "summary": item.get("summary"), "repos": repos,
                        "prep_state": work_items.prep_state(item),
                        **({"priority": b["priority"]} if b.get("priority") else {}),
                        **({"due": b["due"]} if b.get("due") else {}),
                        **({"received_at": b["received_at"]} if b.get("received_at") else {}),
                        **({"source": item["source"]} if item.get("source") else {}),
                        **({"ref": item["ref"]} if item.get("ref") else {}),
                        **({"links": list(item["links"])} if item.get("links") else {}),
                        **({"attachments": list(item["attachments"])} if item.get("attachments") else {}),
                        **({"branch": item["branch"]} if item.get("branch") else {}),
                        **({"requirement_branches": req_branches} if req_branches else {}),
                        "answers": work_items.owner_answers(item)})
        return out

    def start(item_id: str, key: str):
        a2 = build_parser().parse_args([*glob, "work-item", "start", item_id, "--by", "autopilot", "--key", key])
        with _deadline(180, "work-item start"):
            return run(a2)[0]

    def repo_path(name: str):
        return resolve_repo(project()["conf"].root, name)

    def project_root() -> Path:
        return project()["conf"].root

    def available_repos() -> list[dict]:
        p = project()
        return project_repos(p["conf"].root, p["conf"].delivery)

    def repro_pending() -> list[dict]:
        q = project()["q"]
        asked = {r["id"] for r in q.list(None, None, view="decide")}
        out = []
        for item in q.all():
            match = item.get("rule_match") or {}
            rule = item["status"] == "intake" and (match.get("auto_start") is True or bool(match.get("by")))
            if not work_items.awaiting_repro(item) or not (rule or item["_id"] in asked or item.get("repro_released")):
                continue
            priority = (match.get("priority") if rule else None) or work_items.fresh_digest(item).get("priority")
            repos = list(item.get("repos") or [])
            rec = q.data.get(item["_id"])
            req_branches = _linked_requirement_branches(rec, repos or None)
            eff_priority = priority or item.get("priority")
            out.append({"id": item["_id"], "alias": item.get("_alias"), "title": item.get("title"),
                        "type": "bug", "summary": item.get("summary"), "repos": repos,
                        "prep_state": work_items.prep_state(item),
                        **({"priority": eff_priority} if eff_priority else {}),
                        **({"due": item["due"]} if item.get("due") else {}),
                        **({"received_at": item["received_at"]} if item.get("received_at") else {}),
                        **({"rule_match": dict(match)} if rule and isinstance(match, dict) and match else {}),
                        **({"source": item["source"]} if item.get("source") else {}),
                        **({"ref": item["ref"]} if item.get("ref") else {}),
                        **({"links": list(item["links"])} if item.get("links") else {}),
                        **({"attachments": list(item["attachments"])} if item.get("attachments") else {}),
                        **({"branch": item["branch"]} if item.get("branch") else {}),
                        **({"requirement_branches": req_branches} if req_branches else {}),
                        "released": list(item.get("repro_released") or []), "basis": work_items.repro_basis(item),
                        "_order": (eff_priority or "P9", item.get("received_at") or "")})
        out.sort(key=lambda i: i.pop("_order"))
        return out

    def prep_pending() -> list[dict]:
        p = project()
        try:
            with _deadline(60, "work-item sync"):
                work_item_sync.pull_if_stale(a.db)
        except Exception:  # noqa: BLE001
            pass
        q = p["q"]
        pending = q.prep_pending()
        if not pending:
            return []
        open_rows = q.list(None, None, include_future=True)
        all_wis = q.data.q(kind="work_item", text=None)
        recent_work_items = []
        for rec in all_wis:
            td = rec.get("data") or {}
            if td.get("status") in ("done", "cancelled", "released", "declined", "duplicate", "archived"):
                continue
            if p["conf"].project and not work_items.store_model.matches_project(td, p["conf"].project, allow_unscoped=True):
                continue
            recent_work_items.append({
                "ref": data_mod.label(rec),
                "type": td.get("type"),
                "status": td.get("status"),
                "title": td.get("title"),
                **({"legacy": td["legacy"]} if td.get("legacy") else {}),
            })
            if len(recent_work_items) >= 20:
                break
        active_rows = q.list(["in_progress", "verifying"], None)
        active_rows.sort(key=lambda r: r.get("received_at") or "", reverse=True)
        links_by_id = {i["_id"]: list(i.get("links") or []) for i in q.all() if i.get("links")}
        open_work_items = []
        seen_ids: set[str] = set()
        for r in (*open_rows[:30], *active_rows[:20]):
            if r["id"] in seen_ids:
                continue
            seen_ids.add(r["id"])
            entry = {k: r[k] for k in ("number", "alias", "id", "status", "type", "title", "requester") if r.get(k)}
            if links_by_id.get(r["id"]):
                entry["links"] = links_by_id[r["id"]]
            open_work_items.append(entry)
        wi_records = {
            r["id"]: r for r in q.data.get_many([row["id"] for row in pending])
            if isinstance(r, dict) and r.get("id") and "error" not in r
        }
        ctx_summary = {"open_work_items": open_work_items, "recent_work_items": recent_work_items}
        out: list[dict] = []
        for row in pending:
            rec = wi_records.get(row["id"])
            req_branches = _linked_requirement_branches(rec, row.get("repos") or None)
            if req_branches:
                row["requirement_branches"] = req_branches
            row["context"] = ctx_summary
            out.append(row)
        return out

    def auto_dedup(item_id: str | None = None, *, target: str | None = None,
                   attach_to: str | None = None, reason: str | None = None) -> list[dict]:
        """Auto-close clear duplicate work items via structural cross-ref or high-confidence prep."""
        p = project()
        try:
            with _deadline(60, "work-item sync"):
                work_item_sync.pull_if_stale(a.db)
        except Exception:  # noqa: BLE001 - a stale local queue is still a queue
            pass
        q = p["q"]
        with _deadline(60, "work-item auto-dedup"):
            if item_id is not None:
                rec = q.auto_dedup_item(item_id, target=target, attach_to=attach_to, reason=reason)
                res = [rec] if rec is not None else []
            else:
                res = q.auto_dedup_structural()
        if res:
            try:
                with _deadline(60, "work-item sync"):
                    work_item_sync.after_write(a.db)
            except Exception:  # noqa: BLE001 - a sync problem never undoes the dedup decision
                pass
        return res

    def triage_telemetry(*, sr: Path | None = None, config: dict | None = None,
                         now_dt: dt.datetime | None = None, hitl_open=None) -> dict:
        try:
            p = project()
        except cfg.ConfigError:
            return telemetry_triage_mod.empty_result(config)
        try:
            with _deadline(60, "work-item sync"):
                work_item_sync.pull_if_stale(a.db)
        except Exception:  # noqa: BLE001 - a stale local queue is still a queue
            pass
        with _deadline(90, "work-item triage-telemetry"):
            res = telemetry_triage_mod.triage(
                p["q"], sr=sr, config=config, apply=True, now_dt=now_dt, hitl_open=hitl_open,
            )
        if res.get("archived") or res.get("promoted"):
            try:
                with _deadline(60, "work-item sync"):
                    work_item_sync.after_write(a.db)
            except Exception:  # noqa: BLE001
                pass
        return res

    def record_prep(item_id: str, data: dict) -> dict:
        with _deadline(60, "work-item prep-record"):
            res = project()["q"].prep_record(SimpleNamespace(id=item_id, data=data, by="autopilot:prep"))
        try:
            with _deadline(60, "work-item sync"):
                work_item_sync.after_write(a.db)
        except Exception:  # noqa: BLE001
            pass
        return res

    def record_repro(item_id: str, result: dict):
        with _deadline(60, "work-item repro"):
            res = project()["q"].repro_result(
                item_id, result, by="autopilot",
                repos=result.get("repos"), branch=result.get("branch"),
            )
        if res.get("recorded"):
            try:
                with _deadline(60, "work-item sync"):
                    work_item_sync.after_write(a.db)
            except Exception:  # noqa: BLE001
                pass
        return res

    def label(item_id: str) -> str | None:
        try:
            item, _ = project()["q"].load(item_id)
        except Exception:  # noqa: BLE001
            return None
        return data_mod.label(work_items.ident(item))

    def accept(item_id: str, repo: str, branch: str, base: str, *, name: str | None = None) -> dict | None:
        p = project()
        return acceptance.for_tick(
            p["conf"], data_mod.Data(a.db, no_sync=True), item_id, repo, branch, base, name=name,
        )

    def on_completed(item_id: str, event_name: str, ctx: dict) -> dict | None:
        sr_cb = cfg.state_root()
        if sr_cb is None or event_name not in callbacks_mod.EVENTS:
            return None
        p = project()
        db_cb = data_mod.Data(a.db, no_sync=True)
        eff_ctx = dict(ctx) if isinstance(ctx, dict) else {}
        vshots = eff_ctx.pop("verification_screenshots", None)
        if isinstance(vshots, list) and vshots:
            item_cur, _ = p["q"].load(item_id)
            item_ref = item_cur.get("_alias") or item_cur["_id"]
            valid_vshots = [
                s for s in vshots
                if isinstance(s, dict)
                and str(s.get("role") or "").strip().lower() == "verification"
                and media_mod.is_contained_attachment_path(sr_cb, item_ref, s.get("local_path"))
            ]
            if valid_vshots:
                def _persist_vshots(cur):
                    cur_raw = list(cur.get("attachments") or [])
                    cur_clean = media_mod.strip_uncontained_paths(sr_cb, item_ref, cur_raw)
                    input_shas = {
                        str(a.get("sha256")).strip().lower()
                        for a in cur_clean
                        if isinstance(a, dict)
                        and str(a.get("role") or "input").strip().lower() != "verification"
                        and isinstance(a.get("sha256"), str)
                        and a.get("sha256").strip()
                    }
                    safe_vshots = [
                        s for s in valid_vshots
                        if not (isinstance(s.get("sha256"), str) and s["sha256"].strip().lower() in input_shas)
                    ]
                    if not safe_vshots:
                        return {"count": 0}
                    cur["attachments"] = media_mod.merge_attachments(cur_clean, safe_vshots)
                    cur["updated_at"] = work_items.now()
                    return {"count": len(safe_vshots)}
                p["q"].mutate(item_id, _persist_vshots)
        item, _ = p["q"].load(item_id)
        parent_rec = None
        parent_id = item.get("parent")
        if parent_id:
            try:
                parent_rec = db_cb.get(parent_id)
            except data_mod.DataError:
                parent_rec = None
        eff_event = event_name
        if eff_ctx.get("nothing_to_do"):
            # Gate status transitions on actual deployment phase (D-acbc2106).
            wi_phase = item.get("phase")
            wi_status = item.get("status")
            if wi_phase in ("released", "completed") or wi_status in ("released", "done") or eff_ctx.get("released") is True:
                eff_event = "work_item.released"
                eff_ctx["test_deployed"] = True
                eff_ctx["released"] = True
            elif wi_phase in ("test_deployed", "accepted", "merged") or eff_ctx.get("test_deployed") is True:
                eff_event = "work_item.test_deployed"
                eff_ctx["test_deployed"] = True
            else:
                eff_event = "work_item.accepted"
                eff_ctx["test_deployed"] = False
        return callbacks_mod.emit_event(
            p["conf"], db_cb, sr_cb, eff_event,
            work_item=item, parent_rec=parent_rec, context=eff_ctx,
        )

    def collect_intake() -> dict:
        p = project()
        try:
            with _deadline(60, "work-item sync"):
                work_item_sync.pull_if_stale(a.db)
        except Exception:  # noqa: BLE001
            pass
        with _deadline(90, "work-item collect"):
            res = p["q"].collect()
        sr_cb = cfg.state_root()
        cb_warnings: list[str] = []
        _emit_collected_intake_events(p["conf"], p["q"].data, sr_cb, p["q"], res.get("items") or [], warnings=cb_warnings)
        closed_hitl = _close_reconciled_hitl(sr_cb, res.get("reconciled_items") or [], warnings=cb_warnings)
        if closed_hitl:
            res["closed_hitl"] = closed_hitl
        if cb_warnings:
            res.setdefault("warnings", []).extend(cb_warnings)
        if res.get("added") or res.get("reconciled") or res.get("reopened"):
            try:
                with _deadline(60, "work-item sync"):
                    work_item_sync.after_write(a.db)
            except Exception:  # noqa: BLE001
                pass
        return res

    def archive_stale_items(*, bucket: str = "suggestion", days: int | float = 30,
                            by: str = "autopilot", now_dt: dt.datetime | None = None) -> dict:
        try:
            p = project()
        except cfg.ConfigError:
            return {"dry_run": False, "bucket": bucket, "days": days, "count": 0, "archived": []}
        try:
            with _deadline(60, "work-item sync"):
                work_item_sync.pull_if_stale(a.db)
        except Exception:  # noqa: BLE001
            pass
        with _deadline(60, "work-item archive-stale"):
            res = p["q"].archive_stale(bucket=bucket, days=days, by=by, now_dt=now_dt)
        if res.get("archived"):
            try:
                with _deadline(60, "work-item sync"):
                    work_item_sync.after_write(a.db)
            except Exception:  # noqa: BLE001
                pass
        return res

    def split_work_item(parent_ref: str, subtasks: list[dict]) -> list[dict]:
        with _deadline(60, "work-item split"):
            res = project()["q"].split_children(parent_ref, subtasks, by="autopilot:diagnose")
        if res:
            try:
                with _deadline(60, "work-item sync"):
                    work_item_sync.after_write(a.db)
            except Exception:  # noqa: BLE001
                pass
        return res

    def close_nothing_to_do(item_id: str, **kw) -> dict:
        with _deadline(60, "work-item close-nothing-to-do"):
            res = project()["q"].close_nothing_to_do(item_id, **kw)
        if res.get("closed"):
            try:
                with _deadline(60, "work-item sync"):
                    work_item_sync.after_write(a.db)
            except Exception:  # noqa: BLE001
                pass
        return res

    def create_cleanups(parent_id: str, cleanups: list[dict], **kw) -> list[dict]:
        with _deadline(60, "work-item create-cleanups"):
            res = project()["q"].create_cleanup_followups(parent_id, cleanups, **kw)
        if res:
            try:
                with _deadline(60, "work-item sync"):
                    work_item_sync.after_write(a.db)
            except Exception:  # noqa: BLE001
                pass
        return res

    def mark_stale_decision(item_id: str, entries: list[dict], **kw) -> dict:
        with _deadline(60, "work-item mark-stale-decision"):
            res = project()["q"].mark_stale_decision(item_id, entries=entries, **kw)
        if res.get("changed"):
            try:
                with _deadline(60, "work-item sync"):
                    work_item_sync.after_write(a.db)
            except Exception:  # noqa: BLE001
                pass
        return res

    def reconcile_merged(**kw) -> dict:
        import stale_guardrails
        try:
            p = project()
        except cfg.ConfigError:
            return {"dry_run": False, "scanned": 0, "matched": 0, "flagged": [], "skipped": 0}
        with _deadline(120, "work-item reconcile-merged"):
            res = stale_guardrails.reconcile_merged_items(p["q"], **kw)
        if res.get("flagged"):
            try:
                with _deadline(60, "work-item sync"):
                    work_item_sync.after_write(a.db)
            except Exception:  # noqa: BLE001
                pass
        return res

    try:
        _collect_project = cfg.load(a.config).project
    except Exception:  # noqa: BLE001
        _collect_project = None
    collect_intake.project_key = _collect_project or "default"

    def repo_bootstrap(name: str) -> dict | None:
        p = project()
        repos_cfg = (p["conf"].delivery or {}).get("repositories")
        if not isinstance(repos_cfg, dict):
            return None
        entry = repos_cfg.get(name)
        if not isinstance(entry, dict):
            return None
        bcfg = entry.get("worktree_bootstrap")
        return dict(bcfg) if isinstance(bcfg, dict) and bcfg else None

    return {"intake_ready": ready, "intake_start": start, "resolve_repo": repo_path,
            "project_root": project_root, "available_repos": available_repos, "repo_branches": repo_branches,
            "intake_repro_pending": repro_pending, "intake_repro": record_repro,
            "intake_prep_pending": prep_pending, "intake_prep_record": record_prep,
            "intake_auto_dedup": auto_dedup, "intake_telemetry_triage": triage_telemetry, "intake_label": label,
            "self_apply": self_apply_mod.for_tick, "accept": accept, "on_completed": on_completed,
            "ready_reconcile_db": data_mod.Data(a.db, no_sync=True), "intake_collect": collect_intake,
            "intake_archive_stale": archive_stale_items, "intake_split": split_work_item,
            "intake_close_nothing_to_do": close_nothing_to_do, "intake_create_cleanups": create_cleanups,
            "intake_mark_stale_decision": mark_stale_decision, "intake_reconcile_merged": reconcile_merged,
            "repo_bootstrap": repo_bootstrap}


def _retry_intake_item(a, sr: Path, run_id: str) -> dict | None:
    """Best-effort lookup of the latest work item when retrying an item background run."""
    try:
        db_path = autopilot_mod.default_db_path(sr)
        if not db_path.is_file():
            return None
        row = autopilot_mod.RunStore(db_path, read_only=True).get_run(run_id)
        wi_ref = row.get("work_item_ref") if isinstance(row, dict) else None
        if not row or row.get("kind") != "background" or not wi_ref:
            return None
        ap = ((row.get("start_args") or {}).get("autopilot") or {})
        if not isinstance(ap, dict) or not ap.get("item"):
            return None
        conf = cfg.load(a.config)
        rules = _load_effective_rules(conf.rules_path)
        q = work_items.WorkItems(data_mod.Data(a.db), conf.project, rules, delivery_cfg=conf.delivery)
        item, _rev = q.load(wi_ref)
        rec = q.data.get(wi_ref)
        repos = list(item.get("repos") or [])
        req_branches = _linked_requirement_branches_for(conf, q.data, rec, repos or None)
        return {
            **work_items.ident(item),
            "status": item["status"],
            "summary": item.get("summary"),
            "repos": repos,
            **({"source": item["source"]} if item.get("source") else {}),
            **({"ref": item["ref"]} if item.get("ref") else {}),
            **({"links": list(item["links"])} if item.get("links") else {}),
            **({"attachments": list(item["attachments"])} if item.get("attachments") else {}),
            **({"branch": item["branch"]} if item.get("branch") else {}),
            **({"requirement_branches": req_branches} if req_branches else {}),
            "answers": work_items.owner_answers(item),
        }
    except Exception:  # noqa: BLE001 - retry still works without work-item refresh when config/db is absent
        return None


def _prompt_file_sha256(prompt_file: str | None) -> str | None:
    if not prompt_file:
        return None
    p = Path(prompt_file).expanduser()
    if not p.is_file():
        return None
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        return None


def _run_idempotent_cli(sr: Path, request_id: str | None, op: str, payload: dict, fn):
    if request_id is None:
        return fn()
    try:
        req_id = validate_request_id(request_id)
    except ValueError as exc:
        raise autopilot_mod.AutopilotError(f"invalid --retry-request: {exc}", "usage") from exc
    digest = request_digest(op, payload)
    store = RunStore(default_db_path(sr))
    status, rec = store.claim_mutation_request(req_id, op, digest)
    if status == "conflict":
        raise autopilot_mod.AutopilotError(
            f"--retry-request {req_id!r} was already used with different operation or payload",
            "request_conflict",
        )
    if status == "pending":
        raise autopilot_mod.AutopilotError(
            f"--retry-request {req_id!r} is already in progress; check with `delivery run request-show {req_id}`",
            "request_in_progress",
        )
    if status == "completed":
        saved = rec.get("result")
        out = dict(saved) if isinstance(saved, dict) else {"result": saved}
        out["request_id"] = req_id
        out["replayed"] = True
        return out, []
    if status == "failed":
        err = rec.get("error") or {}
        raise autopilot_mod.AutopilotError(
            err.get("message") or f"--retry-request {req_id!r} previously failed",
            err.get("code") or "request_failed",
        )
    try:
        out, warnings = fn()
    except (autopilot_mod.AutopilotError, quota_runs.QuotaRunsError) as exc:
        if getattr(exc, "code", None) == "usage":
            store.release_mutation_request(req_id)
        else:
            store.fail_mutation_request(req_id, exc.code, str(exc))
        raise
    except Exception as exc:
        store.fail_mutation_request(req_id, type(exc).__name__, str(exc))
        raise
    if isinstance(out, dict):
        store.complete_mutation_request(req_id, out)
        out = {**out, "request_id": req_id, "replayed": False}
    else:
        store.complete_mutation_request(req_id, {"result": out})
    return out, warnings


def run_request_show(a):
    """`run request-show <request_id>`: read-only lookup in workflow runs.db."""
    sr = cfg.state_root()
    if sr is None:
        raise autopilot_mod.AutopilotError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
    try:
        req_id = validate_request_id(a.request_id)
    except ValueError as exc:
        raise autopilot_mod.AutopilotError(f"invalid request_id: {exc}", "usage") from exc
    db = default_db_path(sr)
    if not db.is_file():
        raise autopilot_mod.AutopilotError(f"unknown request {req_id!r}", "not_found")
    rec = RunStore(db, read_only=True).get_mutation_request(req_id)
    if rec is None:
        raise autopilot_mod.AutopilotError(f"unknown request {req_id!r}", "not_found")
    return {"found": True, **rec}, []


def _run_control_idempotent(a):
    req_id = getattr(a, "retry_request", None)
    if req_id is None:
        return run_control(a)
    sr = cfg.state_root()
    if sr is None:
        raise autopilot_mod.AutopilotError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
    payload = {"run_id": a.run_id}
    if a.rcmd == "send":
        payload["text"] = a.text
    elif a.rcmd == "abandon":
        payload["reason"] = a.reason
    return _run_idempotent_cli(sr, req_id, f"run.{a.rcmd}", payload, lambda: run_control(a))


def _run_quota_idempotent(a):
    sr = cfg.state_root()
    if sr is None:
        raise quota_runs.QuotaRunsError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
    if a.rcmd == "start" and bool(getattr(a, "dry_run", False)):
        return quota_runs.dispatch(a, sr)
    cwd_raw = getattr(a, "cwd", "") or ""
    cwd_norm = str(Path(cwd_raw).expanduser().resolve()) if cwd_raw else ""
    payload = {
        "task_type": a.task_type,
        "kind": a.kind,
        "cwd": cwd_norm,
        "prompt_file": a.prompt_file,
        "prompt_sha256": _prompt_file_sha256(a.prompt_file),
        "work_item": getattr(a, "work_item", None),
        "pool": a.pool,
        "scheduled": bool(getattr(a, "scheduled", False)),
        "impl_host": a.impl_host,
        "write": a.write,
        "timeout": a.timeout,
        "tools": a.tools,
        "out": getattr(a, "out", None),
        "run_id": getattr(a, "run_id", None),
        "nonce": getattr(a, "nonce", None),
        "adhoc": bool(getattr(a, "adhoc", False)),
        "require_binding": bool(getattr(a, "require_binding", False)),
        "deps": list(getattr(a, "deps", None) or ()),
        "parent_run": getattr(a, "parent_run", None),
        "enqueue": bool(a.rcmd == "create" or getattr(a, "enqueue", False)),
    }
    return _run_idempotent_cli(sr, a.retry_request, f"run.{a.rcmd}", payload, lambda: quota_runs.dispatch(a, sr))


def run_control(a):
    """`run send|stop|retry|abandon|release`: thin writers; the autopilot tick does the resuming (autopilot.py)."""
    sr = cfg.state_root()
    if sr is None:
        raise autopilot_mod.AutopilotError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
    if a.rcmd == "send":
        out = autopilot_mod.send(sr, a.run_id, a.text)
    elif a.rcmd == "retry":
        out = autopilot_mod.retry(sr, a.run_id, intake_item=_retry_intake_item(a, sr, a.run_id))
    elif a.rcmd == "abandon":
        out = autopilot_mod.abandon(sr, a.run_id, reason=a.reason)
    elif a.rcmd == "release":
        out = autopilot_mod.release(sr, a.run_id)
    else:
        out = autopilot_mod.stop(sr, a.run_id)
    warnings = []
    if a.rcmd not in ("stop", "abandon", "release"):
        try:
            enabled = bool(autopilot_config.load(sr).get("enabled"))
        except autopilot_config.AutopilotConfigError:
            enabled = False
        if not enabled:
            warnings.append("autopilot is disabled: nothing resumes the run until it is enabled")
    return out, warnings


def run_autopilot(a):
    """`autopilot tick|status|history|trigger`: the tick wires intake, repositories and the launcher in here."""
    sr = cfg.state_root()
    if sr is None:
        raise autopilot_mod.AutopilotError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
    warnings: list[str] = []
    if a.apcmd == "status":
        return autopilot_mod.status(sr), warnings
    if a.apcmd == "history":
        return scheduling_history.summarize(
            sr,
            window_min=a.window_min,
            export_records=bool(a.export),
            limit=a.limit,
        ), warnings
    if a.apcmd == "trigger":
        if a.status_job:
            return autopilot_mod.status_trigger(sr), warnings
        if a.uninstall_job:
            res = autopilot_mod.uninstall_trigger(sr, label=a.label)
            if not res.get("ok"):
                errs = res.get("errors") or []
                detail = res.get("error") or ("; ".join(str(e) for e in errs) if errs else "trigger uninstall failed")
                raise autopilot_mod.AutopilotError(detail, "runtime")
            return res, warnings
        if a.install_job:
            try:
                workdir = cfg.load(a.config).root
            except cfg.ConfigError:
                workdir = None
            res = autopilot_mod.install_trigger(sr, workdir=workdir, label=a.label, load=not a.no_load)
            if not res.get("ok"):
                raise autopilot_mod.AutopilotError(res.get("error") or "trigger install failed", "runtime")
            return res, warnings
        if not a.print_job:
            raise autopilot_mod.AutopilotError(
                "pass --print, --install, --uninstall, or --status", "usage"
            )
        try:
            workdir = cfg.load(a.config).root
        except cfg.ConfigError:
            workdir = None
        return {"job": autopilot_mod.render_trigger(sr, workdir=workdir),
                "note": "printed only; nothing was installed (pass --install to opt in)"}, warnings
    out = autopilot_mod.tick(sr, hitl_ctx=_hitl_ctx(a), intake_only=a.work_item_ref, **autopilot_hooks(a))
    return out, warnings


def run_landscape(a):
    """`status`, `workbench render`, and `workbench serve`: read-only views (actions delegate via server)."""
    sr = cfg.state_root()
    if sr is None:
        raise autopilot_mod.AutopilotError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
    warnings: list[str] = []
    conf_loaded = None
    try:
        conf_loaded = cfg.load(a.config)
        project = conf_loaded.project
    except cfg.ConfigError as exc:
        project = None
        warnings.append(f"no project config, intake is not project-filtered: {exc}")
    if a.cmd == "workbench" and getattr(a, "wbcmd", None) == "serve":
        try:
            srv = workbench_server.create_server(
                state_root=sr,
                host=a.host,
                port=a.port,
                allow_non_loopback=a.allow_non_loopback,
                token=a.token,
                db=data_mod.Data(a.db, no_sync=True),
                project=project,
                lease_dir=lease_dir(a, required=False),
                config_path=a.config,
                db_path=a.db,
            )
        except workbench_server.WorkbenchServerError as exc:
            raise autopilot_mod.AutopilotError(str(exc), "usage") from exc
        bound_host, bound_port = srv.server_address[:2]
        url = f"http://{bound_host}:{bound_port}/"
        print(f"loome workbench listening on {url}", file=sys.stderr, flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.stop_event.set()
            srv.server_close()
        return {"served": url}, warnings
    if a.cmd == "workbench":
        try:
            records_pull = work_item_sync.load_records_pull()
            if records_pull is not None:
                _pulled, pull_warnings = records_pull.pull_if_stale(a.db)
                warnings.extend(pull_warnings)
        except Exception as exc:  # noqa: BLE001 - workbench render degrades gracefully offline
            warnings.append(f"records pull skipped: {type(exc).__name__}: {exc}")
    snap_repro_cannot = repro_cannot(conf_loaded, sr)
    no_sync_db = data_mod.Data(a.db, no_sync=True)
    snap = landscape.snapshot(sr, db=no_sync_db, project=project, lease_dir=lease_dir(a, required=False),
                             full=getattr(a, "full", False), repro_cannot=snap_repro_cannot)
    warnings.extend(snap["warnings"])
    if a.cmd == "status":
        if getattr(a, "view", "snapshot") == "dashboard":
            return dashboard.from_snapshot(snap, sr, warnings=warnings), warnings
        return snap, warnings
    try:  # only the page shows it: `status` is read often and this walks every repository
        snap["branches"], more = branches_mod.overview(cfg.load(a.config), sr, no_sync_db)
        warnings.extend(more)
    except Exception as exc:  # noqa: BLE001 - one unreadable source must not hide the page
        snap["warnings"].append(f"branches: {type(exc).__name__}: {exc}")
        warnings.append(snap["warnings"][-1])
    out = Path(a.out).expanduser() if a.out else landscape.default_page_path(sr)
    return landscape.render_page(snap, out, warnings), warnings


def run_branches(a):
    """`branches …`: the overview and the plan only read; `clean` removes only with the id of a confirmed plan."""
    sr = cfg.state_root()
    if sr is None:
        raise branches_mod.BranchesError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
    if a.brcmd == "restore":
        return branches_mod.restore(sr, a.record_id, a.branch)
    if a.brcmd == "reconcile":
        try:
            conf = cfg.load(a.config)
            rr = lambda name: resolve_repo(conf.root, name)  # noqa: E731
        except cfg.ConfigError:
            rr = None
        return ready_reconcile_mod.reconcile(sr, db=data_mod.Data(a.db), apply=a.apply, resolve_repo=rr), []
    if a.brcmd == "sync":
        return branch_sync_mod.sync_all(sr, repos=a.repo, check_only=a.check_only), []
    if a.brcmd == "push":
        target_repo = personal_main.resolve_repo(a.repo)
        delivery_cfg = cfg.load(a.config, cwd=target_repo).delivery
        return branch_push.push(sr, testing.RunLookup(data_mod.Data(a.db)), repo_arg=a.repo, branch=a.branch,
                                remote=a.remote, run_refs=a.run, dry_run=a.dry_run, delivery_cfg=delivery_cfg)
    conf, db = cfg.load(a.config), data_mod.Data(a.db, no_sync=True)
    if a.brcmd == "overview":
        return branches_mod.overview(conf, sr, db, roots=a.root, limit=a.limit)
    if a.brcmd == "clean":
        return branches_mod.clean(conf, sr, db, lease_dir(a), plan_path=Path(a.plan).expanduser(), apply=a.apply,
                                  exclude_branch=a.exclude_branch, exclude_path=a.exclude_path)
    return branches_mod.plan(conf, sr, db, lease_dir(a), roots=a.root, exclude_branch=a.exclude_branch,
                             exclude_path=a.exclude_path, count_only=a.count_only, idle_days=a.idle_days,
                             sizes=not a.no_sizes, limit=a.limit, out=Path(a.out).expanduser() if a.out else None)


def run_delivery(a):
    """`delivery audit`: strictly read-only Desired-vs-Observed drift audit."""
    sr = Path(a.state_root).expanduser() if a.state_root else cfg.state_root()
    if sr is None:
        raise delivery_audit_mod.DeliveryAuditError(
            "no state root found (set LOOME_STATE_ROOT, pass --state-root, or install loome)", "usage",
        )
    try:
        conf = cfg.load(a.config)
        rr = lambda name: resolve_repo(conf.root, name)  # noqa: E731
    except cfg.ConfigError:
        rr = None
    db = None
    db_arg = a.db
    if db_arg is None and a.state_root:
        cand = sr / "data" / "loome.db"
        if cand.is_file() and not cand.is_symlink():
            db_arg = str(cand)
        else:
            db_arg = ""
    if db_arg != "":
        try:
            db = data_mod.Data(db_arg, no_sync=True)
        except (data_mod.DataError, ValueError, OSError):
            db = None
    limit = None if a.all else a.limit
    return delivery_audit_mod.audit(
        sr,
        db=db,
        resolve_repo=rr,
        roots=a.root,
        limit=limit,
        stale_behind=a.stale_behind,
    )


def run_worktree(a):
    """`worktree ensure|unbind|gc|adopt|bind|list-unbound|list`: worktree lifecycle & binding."""
    sr = cfg.state_root()
    if sr is None:
        raise worktree_bind_mod.WorktreeBindError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
    if a.wtcmd == "list":
        return {"bindings": worktree_bind_mod.list_bindings(sr)}
    if a.wtcmd == "ensure":
        return worktree_bind_mod.ensure_worktree(
            sr,
            a.repo,
            work_item_ref=a.work_item,
            branch=a.branch,
            base=a.base,
            worktrees_root=a.root,
            session_id=a.session,
            host=a.host,
            title=a.title,
        )
    if a.wtcmd == "unbind":
        return worktree_bind_mod.unbind_worktree(sr, a.path)
    if a.wtcmd == "gc":
        delivery_cfg = cfg.load(a.config).delivery
        return worktree_gc_mod.gc(
            sr,
            db=data_mod.Data(a.db),
            apply=bool(a.apply and not a.dry_run),
            roots=a.root,
            stale_days=a.stale_days,
            artifact_strip_days=a.artifact_days,
            delivery_cfg=delivery_cfg,
        )
    if a.wtcmd == "list-unbound":
        roots = a.root
        if not roots:
            try:
                conf = cfg.load(a.config)
                roots = (conf.delivery.get("branches") or {}).get("roots") or None
            except cfg.ConfigError:
                roots = None
        return worktree_bind_mod.list_unbound(sr, roots=roots, include_main=a.include_main)
    if a.wtcmd == "bind":
        return worktree_bind_mod.bind_worktree(
            sr, a.path, work_item_ref=a.work_item,
            session_id=a.session, host=a.host, title=a.title, source="bind",
        )
    try:
        project = cfg.load(a.config).project
    except cfg.ConfigError:
        project = None
    return worktree_bind_mod.adopt_worktree(
        sr, a.path, work_item=a.work_item,
        title=a.title, session=a.session, host=a.host, db=data_mod.Data(a.db), project=project,
    )


def run_stops(a):
    """`stops …`: bindings, the acceptance-criteria gate, modes, report, proposals, watchdog."""
    sr = cfg.state_root()
    if sr is None:
        raise stops_mod.StopsError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
    st = stops_mod.store
    if a.stcmd in ("track", "progress"):
        return stops_mod.session_work(sr, data_mod.Data(a.db), cfg.load(a.config).project, a)
    if a.stcmd == "bind":
        if not (a.session or a.cwd):
            return stops_mod.declare(sr, a.work_item)
        return st.bind(sr, a.work_item, session=a.session, cwd=a.cwd, desktop_session=a.desktop_session)
    if a.stcmd == "unbind":
        return st.unbind(sr, a.work_item)
    if a.stcmd == "lookup":
        found = st.lookup(sr, a.session, a.cwd, learn=False)
        return {"bound": bool(found), "work_item": found["issue"]["ref"] if found else None,
                "via": found["via"] if found else None}
    if a.stcmd == "ready":
        criteria = st.normalize_criteria(a.criterion)
        if not criteria:
            try:
                criteria = st.normalize_criteria(data_mod.Data(a.db).get(a.work_item)["data"].get("acceptance"))
            except Exception:  # noqa: BLE001
                criteria = []
        return st.mark_ready(sr, a.work_item, criteria or None)
    if a.stcmd == "criteria":
        return st.mark_criteria(sr, a.work_item, met=a.met, unmet=a.unmet)
    if a.stcmd == "done":
        out = st.mark_done(sr, a.work_item)
        try:
            project = cfg.load(a.config).project
        except cfg.ConfigError:
            project = None
        stops_mod.sync_done_status(data_mod.Data(a.db), a.work_item, project=project)
        return out
    if a.stcmd == "pause":
        return st.set_paused(sr, a.work_item, not a.off)
    if a.stcmd == "mode":
        if bool(a.cause) != bool(a.mode):
            raise stops_mod.StopsError("mode takes a cause and a mode, or neither", "usage")
        return {"modes": st.set_mode(sr, a.cause, a.mode) if a.cause else st.load_modes(sr)}
    if a.stcmd == "ask":
        return stops_mod.ask(sr, a.work_item, gate=a.gate, title=a.title, body=a.body, choices=a.choice,
                             recommended=a.recommended, notify_ctx=_hitl_ctx(a))
    if a.stcmd == "report":
        return stops_mod.report(sr, days=a.days, issue=a.work_item)
    if a.stcmd == "proposals":
        return stops_mod.proposals(Path(a.audit))
    if a.stcmd == "index":
        return stops_mod.refresh_index(sr, stops_mod.index_records(data_mod.Data(a.db)))
    if a.stcmd == "backfill":
        indexed = stops_mod.refresh_index(sr, stops_mod.index_records(data_mod.Data(a.db)))
        return {"index": indexed, **stops_mod.backfill(sr, days=a.days)}
    if a.stcmd == "watchdog":
        if st.index_stale(sr):  # the scheduled task keeps the index fresh for the hooks (only its pre-check reads the store)
            try:
                stops_mod.refresh_index(sr, stops_mod.index_records(data_mod.Data(a.db)))
            except Exception:  # noqa: BLE001 - a stale index only delays automatic binding
                pass
        return stops_mod.watchdog(sr, a.session, mark=a.mark)
    if a.stcmd == "checkpoint":
        return stops_mod.checkpoint_cmd(sr, a, db=data_mod.Data(a.db))
    if a.stcmd == "diagnose":
        return stops_mod.diagnose_cmd(sr, a, db=data_mod.Data(a.db))
    if a.stcmd == "resume-prompt":
        return stops_mod.resume_prompt_cmd(sr, a, db=data_mod.Data(a.db))
    if a.stcmd == "audit":
        return stops_mod.audit_cmd(sr, a)
    return stops_mod.task_prompt(a.task_name)


def run_evolve(a):
    sr = cfg.state_root()
    if sr is None:
        raise evolve_mod.EvolveError("usage", "no state root found (set LOOME_STATE_ROOT or install loome)")
    if a.evcmd == "collect":
        return evolve_mod.collect(sr, out_dir=a.out, limit=a.limit, db=data_mod.Data(a.db))
    if a.evcmd == "propose":
        return evolve_mod.propose(sr, out_dir=a.out, limit=a.limit, db=data_mod.Data(a.db))
    if a.evcmd == "record":
        if a.payload:
            payload = read_payload(a.payload)
            if not isinstance(payload, dict):
                raise evolve_mod.EvolveError("usage", "record --payload must be a JSON object")
            allowed = frozenset({
                "title", "lens", "risk_tier", "evidence_summary", "changed_files", "safety_paths",
                "scorecard", "fingerprint", "branch", "rollback_ref", "status", "impact",
                "confidence", "review_effort", "open_hitl",
            })
            unknown = sorted(set(payload) - allowed)
            if unknown:
                raise evolve_mod.EvolveError("usage", f"unknown record payload key(s): {', '.join(unknown)}")
            if "title" not in payload:
                raise evolve_mod.EvolveError("usage", "record --payload requires 'title'")
            return evolve_mod.record_proposal(sr, **payload)
        if not a.title:
            raise evolve_mod.EvolveError("usage", "record requires --title or --payload")
        scorecard = {
            "check_pass": bool(a.check_pass),
            "bench_screen_delta": a.bench_screen_delta,
            "bench_heldout_delta": a.bench_heldout_delta,
            "interruptions_delta": a.interruptions_delta,
            "context_budget_delta": a.context_budget_delta,
            "review_clean": True if a.review_clean else None,
        }
        return evolve_mod.record_proposal(
            sr,
            title=a.title,
            lens=a.lens,
            risk_tier=a.tier,
            evidence_summary=a.evidence,
            changed_files=a.files,
            safety_paths=a.safety_paths,
            scorecard=scorecard,
            fingerprint=a.fingerprint,
            branch=a.branch,
            rollback_ref=a.rollback_ref,
            status=a.status,
            open_hitl=not a.no_hitl,
        )
    if a.evcmd == "brief":
        return evolve_mod.build_brief(sr, limit=a.limit)
    if a.evcmd == "approve":
        return evolve_mod.approve(sr, a.id, by=a.by)
    if a.evcmd == "reject":
        return evolve_mod.reject(sr, a.id, by=a.by, suppress_days=a.suppress_days, reason=a.reason)
    if a.evcmd == "rollback":
        os.chdir(Path.home())
        return evolve_mod.rollback_proposal(
            sr, a.ref, by=a.by, repo=feedback_mod._loome_source_checkout(), push=a.push
        )
    return evolve_mod.status(sr)


def run_model_tiers(a):
    sr = cfg.state_root()
    if a.mtcmd == "show":
        if a.host:
            reg = model_tiers_mod.get_effective_registry(a.host, state_root=sr)
            if reg is None:
                raise model_tiers_mod.ModelTierError(f"unknown host {a.host!r}", "not_found")
            return reg
        hosts = model_tiers_mod.discover_hosts()
        return {
            "tiers": list(model_tiers_mod.TIERS),
            "efforts": list(model_tiers_mod.EFFORTS),
            "hosts": {h: model_tiers_mod.get_effective_registry(h, state_root=sr) for h in hosts},
        }
    if a.mtcmd == "resolve":
        return model_tiers_mod.resolve(a.host, a.spec, state_root=sr)
    if a.mtcmd == "pin":
        return model_tiers_mod.pin_tier(
            a.host, a.tier, a.model, default_effort=a.effort, reason=a.reason,
        )
    if a.mtcmd == "unpin":
        return model_tiers_mod.unpin_tier(a.host, a.tier)
    if sr is None:
        raise model_tiers_mod.ModelTierError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
    if a.mtcmd == "refresh":
        if not a.available and not a.preflight:
            raise model_tiers_mod.ModelTierError(
                "refresh requires verification: pass --available <model_id> (from local CLI probe) and/or --preflight",
                "usage",
            )
        preflight_fn = None
        if a.preflight:
            from core.runner.port import RunnerRequest  # noqa: PLC0415
            from core.runner.registry import discover_runners  # noqa: PLC0415
            runners = discover_runners(model_tiers_mod._default_adapters_root())
            runner = runners.get(a.host)
            if runner is None or not hasattr(runner, "build_argv") or not hasattr(runner, "parse_output"):
                raise model_tiers_mod.ModelTierError(
                    f"host {a.host!r} has no runner smoke probe implementation",
                    "preflight_failed",
                )

            def preflight_fn(_host: str, _tier: str, model_id: str) -> dict:
                req = RunnerRequest(
                    prompt="Reply OK.", cwd=Path.cwd(), model=model_id,
                    write_access=False, restricted=True, persist_session=False,
                    disable_slash_commands=True, timeout=30,
                    extra_env=(runner.job_env() or {}) if hasattr(runner, "job_env") else {},
                )
                if hasattr(runner, "preflight"):
                    pre = runner.preflight(req)
                    if not getattr(pre, "ok", False):
                        return {"ok": False, "cause": getattr(pre, "cause", "") or "preflight_failed"}
                try:
                    parsed = quota_runs._execute(runner, req, lambda _pid: None)
                except quota_runs.ExecFailure as exc:
                    if exc.code == "unsupported_request":
                        return {"ok": False, "cause": exc.detail or "unsupported_request"}
                    if exc.code == "spawn_failed":
                        return {"ok": False, "cause": f"exec_failed: {exc.detail}"}
                    return {"ok": False, "cause": exc.code}
                if parsed.status == "done" and not parsed.is_error and parsed.exit_code == 0:
                    return {"ok": True, "cause": ""}
                cause = (
                    parsed.error_code
                    or parsed.error_message
                    or (parsed.status if parsed.status != "done" else f"exit_{parsed.exit_code}")
                )
                return {"ok": False, "cause": str(cause)}

        updates = read_payload(a.payload)
        return model_tiers_mod.apply_refresh(
            sr, a.host, updates,
            available_models=a.available,
            preflight_fn=preflight_fn,
            sources=a.source,
            reason=a.reason,
        )
    if a.mtcmd == "rollback":
        return model_tiers_mod.rollback(sr, a.host, entry_id=a.id)
    return {"entries": model_tiers_mod.list_history(sr, host=a.host, limit=a.limit)}


def passthrough(args) -> int:
    """`delivery.py data …`: the same command line, envelope and exit code as `loome data`."""
    import subprocess
    arg_list = list(args)
    i = 0
    while i < len(arg_list):
        if arg_list[i] == "--db" and i + 1 < len(arg_list):
            i += 2
        elif arg_list[i].startswith("--db=") or arg_list[i] == "--no-sync":
            i += 1
        else:
            break
    subcmd = arg_list[i] if i < len(arg_list) else ""
    non_dry_write = "--dry-run" not in arg_list and subcmd in ("add", "update", "link")
    if non_dry_write:
        proc = subprocess.run(
            [sys.executable, "-B", str(data_mod.cli_path()), *arg_list],
            capture_output=True, text=True,
        )
        if proc.stdout:
            sys.stdout.write(proc.stdout)
        if proc.stderr:
            sys.stderr.write(proc.stderr)
        if proc.returncode == 0:
            try:
                import stale_guardrails
                stale_guardrails.propagate_from_data_cli_args(None, arg_list, stdout_text=proc.stdout)
            except Exception:  # noqa: BLE001 - propagation never alters passthrough exit or stdout
                pass
        return proc.returncode
    proc = subprocess.run([sys.executable, "-B", str(data_mod.cli_path()), *arg_list])
    return proc.returncode


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    # `data` passes everything after it through; global flags before it still apply.
    head, rest = [], list(argv)
    while rest:
        if rest[0] in ("--db", "--config") and len(rest) >= 2:
            head, rest = head + rest[:2], rest[2:]
        elif rest[0].startswith(("--db=", "--config=")):
            flag, val = rest[0].split("=", 1)
            head, rest = head + [flag, val], rest[1:]
        else:
            break
    if rest[:1] == ["data"]:
        db = head[head.index("--db") + 1] if "--db" in head else None
        return passthrough((["--db", db] if db else []) + rest[1:])
    if rest[:2] == ["decisions", "promote"]:
        a = build_decisions_promote_parser().parse_args(head + rest[2:])
    else:
        a = build_parser().parse_args(argv)
    try:
        out, warnings = run(a)
    except data_mod.DataError as exc:
        emit({"schema": 1, "ok": False, "error": {"code": exc.code, "message": str(exc), **exc.extra}})
        return EXIT_CONFLICT if exc.exit_code == 3 else EXIT_ERROR
    except personal_main.PersonalMainError as exc:
        emit({"schema": 1, "ok": False, "error": {"code": exc.code, "message": str(exc), **exc.extra}})
        if exc.code == "usage":
            return EXIT_USAGE
        return EXIT_CONFLICT if exc.code == "conflict" else EXIT_ERROR
    except branches_mod.BranchesError as exc:
        emit({"schema": 1, "ok": False, "error": {"code": exc.code, "message": str(exc), **exc.extra}})
        return {"usage": EXIT_USAGE, "partial": EXIT_CONFLICT}.get(exc.code, EXIT_ERROR)
    except (testing.TestsError, checks_mod.ChecksError, self_apply_mod.SelfApplyError, evolve_mod.EvolveError,
            model_tiers_mod.ModelTierError, media_mod.MediaError) as exc:
        emit({"schema": 1, "ok": False, "error": {"code": exc.code, "message": str(exc), **(getattr(exc, "extra", None) or {})}})
        return EXIT_USAGE if exc.code == "usage" else EXIT_ERROR
    except leases.LeaseError as exc:
        emit({"schema": 1, "ok": False, "error": {"code": exc.code, "message": str(exc), **exc.extra}})
        return {"usage": EXIT_USAGE, "busy": EXIT_CONFLICT}.get(exc.code, EXIT_ERROR)
    except (ports.PortsError, handoff_drafts.HandoffError, callback_relay.RelayError, quota_runs.QuotaRunsError,
            autopilot_mod.AutopilotError, stops_mod.StopsError, telemetry_mod.TelemetryError,
            scheduling_history.SchedulingHistoryError,
            ready_reconcile_mod.ReconcileError, worktree_bind_mod.WorktreeBindError,
            worktree_gc_mod.WorktreeGcError, branch_sync_mod.BranchSyncError,
            delivery_audit_mod.DeliveryAuditError) as exc:
        extra = getattr(exc, "extra", None) or {}
        emit({"schema": 1, "ok": False, "error": {"code": exc.code, "message": str(exc), **extra}})
        if exc.code in ("lease_held", "lease_needed", "request_conflict", "request_in_progress", "partial_conflict"):
            return EXIT_CONFLICT
        return EXIT_USAGE if exc.code == "usage" else EXIT_ERROR
    except (work_items.WorkItemError, gates.GateError, cfg.ConfigError, decision_check.DecisionCheckError,
            decision_promote.DecisionPromoteError, signals_mod.SignalError, feedback_mod.FeedbackError,
            inputs_mod.InputLedgerError, callbacks_mod.CallbackError, handoff_routing.RoutingError,
            observations_mod.ObservationError, assets_mod.AssetError, digest_router_mod.DigestError) as exc:
        code = getattr(exc, "code", "invalid")
        extra = getattr(exc, "extra", {})
        emit({"schema": 1, "ok": False, "error": {"code": code, "message": str(exc), **extra}})
        if code == "usage":
            return EXIT_USAGE
        return EXIT_CONFLICT if code in ("conflict", "claimed", "stale") else EXIT_ERROR
    except ValueError as exc:
        emit({"schema": 1, "ok": False, "error": {"code": "invalid", "message": str(exc)}})
        return EXIT_ERROR
    if getattr(a, "cmd", None) == "delivery" and getattr(a, "dlvcmd", None) == "audit" and getattr(a, "format", "json") == "text":
        sys.stdout.write(delivery_audit_mod.format_text(out))
        return EXIT_OK
    emit({"schema": 1, "ok": True, "data": out, "warnings": warnings})
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
