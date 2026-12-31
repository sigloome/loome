"""The unified work-item queue: requests, backlog items, epics, bugs and tasks (Scheme B).

Records are `work_item` (`wi-`/`WI-`) records in the loome data store with per-record
`visibility` (`private` | `shared`). Private channel/raw provenance fields
(`channel_origin`, `reports`, `prep`, `callbacks`, `rule_match`, `repro_attempt`) live on
a linked private `feedback` (`fb-`/`FB-`) sidecar (`FB- --sources--> WI-`), never on the
`work_item` record itself, so promoting a `work_item` from `private` to `shared` never
fails validation or leaks history.

Rules may only auto-accept; declining, deferring, asking for information and marking
duplicates are human decisions, except that a bug the autopilot's repro run could not
reproduce is declined with the reason code `cannot_reproduce` (D-52037868). A bug is
accepted only with a reproduction on record.
Python standard library only.
"""

from __future__ import annotations

import datetime as dt
import errno
import hashlib
import inspect
import json
import math
import os
import random
import re
import socket
import stat
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Callable
from urllib.parse import parse_qs, urlsplit, urlunsplit

from data import Data, DataError, label, numbers
import callbacks as callbacks_mod
import inputs as inputs_mod
import media as media_mod

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
if str(LOOME_ROOT) not in sys.path:
    sys.path.append(str(LOOME_ROOT))

from core.store import model as store_model  # noqa: E402

CORE_SOURCES = ("bot", "chat", "manual", "telemetry", "self-proposed", "other")
BUCKETS = store_model.WORK_ITEM_BUCKETS
DEFAULT_BUCKET = "work"
VIEWS = ("triage", "ready", "waiting", "snoozed", "future", "telemetry", "suggestions", "archived", "prep", "decide")
TYPES = store_model.WORK_ITEM_TYPES
DEFAULT_TYPE = store_model.DEFAULT_WORK_ITEM_TYPE
KINDS = TYPES
VISIBILITIES = store_model.WORK_ITEM_VISIBILITIES
CONDITIONS = ("source", "requester", "assignee", "type", "kind", "space", "project", "repo", "lane", "text_any")
RULE_ACTIONS = ("accept", "triage", "block_auto_start")
PRIORITIES = ("P0", "P1", "P2", "P3")
IMMEDIATE_PRIORITIES = ("P0", "P1")
STATES = store_model.WORK_ITEM_STATES
OPEN_STATES = ("intake", "needs_info", "ready", "deferred")
PROMOTED_STATES = store_model.PROMOTED_WORK_ITEM_STATES
PRIVATE_ONLY_FIELDS = store_model.PRIVATE_ONLY_WORK_ITEM_FIELDS
PRIVATE_ONLY_SET = frozenset(PRIVATE_ONLY_FIELDS)


def _repos_match_filter(item_repos: list[str] | tuple[str, ...], wanted: list[str]) -> bool:
    """Match `item_repos` entries (`<repo>` or `<repo>:<branch>`) against requested repo filters."""
    parsed_wanted = [store_model.parse_repo_ref(w) for w in wanted if isinstance(w, str) and w]
    for entry in item_repos or ():
        if not isinstance(entry, str) or not entry:
            continue
        repo, branch = store_model.parse_repo_ref(entry)
        if not repo:
            continue
        for w_repo, w_branch in parsed_wanted:
            if w_repo and repo == w_repo and (w_branch is None or branch == w_branch):
                return True
    return False
SIDECAR_PROVENANCE_FALLBACK_FIELDS = ("summary", "requester", "links", "ref", "source", "history")
DECISIONS = {
    "accept": "ready",
    "decline": "declined",
    "defer": "deferred",
    "duplicate": "duplicate",
    "needs_info": "needs_info",
}
# Decisions allowed from each state. Ready items may be re-accepted (new priority or
# auto_start) or deferred; declining or marking duplicate goes through deferred first.
DECIDABLE = {
    "intake": set(DECISIONS),
    "deferred": set(DECISIONS),
    "needs_info": set(DECISIONS),
    "ready": {"accept", "defer"},
}
EDITABLE = OPEN_STATES
LINK_TARGETS = {
    "derived_from": ("work_item", "decision"),
    "depends_on": ("work_item",),
    "relates": ("work_item", "decision"),
    "blocks_release": ("work_item",),
    "warns_release": ("work_item",),
    "blocks_completion": ("work_item",),
}
LINK_RELS = tuple(LINK_TARGETS)
PRE_RELEASE_RELS = ("blocks_release", "warns_release")
BLOCKS_COMPLETION_REL = "blocks_completion"
PRE_RELEASE_MODES = ("auto", "hard", "soft")
MODE_TO_REL = {"hard": "blocks_release", "soft": "warns_release"}
REL_TO_MODE = {"blocks_release": "hard", "warns_release": "soft"}
CLOSED_PRE_RELEASE_STATES = ("done", "released", "declined", "duplicate", "cancelled", "archived")
COMPLETION_CLOSED_STATES = ("done", "declined", "duplicate", "cancelled", "archived")
# Archived telemetry reason codes that represent an explicit human decision to keep the gate/behaviour;
# reconcile must never reopen items archived with one of these codes on recurrence.
NON_REOPENING_ARCHIVE_REASON_CODES = frozenset({"keep_gate", "expected", "audit_keep_gate"})
RESOLVED_WORK_STATES = ("released", "done")
# Legacy state mappings for inputs/migration compatibility.
LEGACY_STATE = {"new": "intake", "accepted": "ready", "linked": "in_progress", "started": "in_progress", "draft": "ready"}
RETRIES = 6
# `prep`: the intake processor's stored result (lives on linked private `feedback` sidecar).
PREP_STATES = ("intake", "needs_info", "ready")
PREP_TYPES = ("bug", "feature", "digest_only")
PREP_CONFIDENCE = ("high", "medium", "low")
PREP_SUMMARY_MAX = 300
# Open questions for the owner: shown in the HITL item and answered with `hitl answer --text`.
PREP_QUESTIONS_MAX = 5
PREP_QUESTION_CHARS = 200
PREP_KEYS = ("type", "summary", "confidence", "path", "commits", "digest", "questions", "repos", "branch",
             "already_implemented", "already_implemented_evidence", "decision_superseded")
# Set by the CLI; values in the input are ignored.
PREP_SERVER_KEYS = ("at", "by", "host", "basis")
DIGEST_KEYS = ("group", "duplicate_of", "attach_to", "parent", "relates", "derived_from", "depends_on",
               "blocks_release", "warns_release", "blocks_completion", "type", "kind", "priority", "decision", "reason")
DIGEST_REF_LISTS = ("relates", "derived_from", "depends_on", "blocks_release", "warns_release", "blocks_completion")
# `delivery.intake_processor`: defaults when absent.
PUSH_DEFAULTS = {"times": ["09:30", "13:30"], "weekdays_only": True}
PREP_PATH_PREFIX = "research/work-items/"
# Fixed labels for the decision enum in the owner message (structural, not free-text copy).
PUSH_DECISION_LABELS = {"accept": "接受", "defer": "推迟", "decline": "拒绝", "duplicate": "重复",
                        "needs_info": "待补充"}
# Fixed labels of the quick replies in the owner message (structural, not parsed back by code).
FOLLOW_UP_LABEL = "展开说说"
# Why a decision cannot be taken on an item right now (`blocked_code`): code -> (error code, message).
BLOCKED = {
    "state": ("state", "the item's state does not allow it"),
    "needs_repro": ("gate", "a bug is accepted only with a reproduction: record it with `work-item repro` first "
                            "(docs/bug-workflow.md)"),
    "no_one_to_ask": ("usage", "needs_info needs someone to answer and the item has no requester; "
                               "use `work-item decide --waiting-on`"),
    "no_duplicate_target": ("usage", "duplicate needs a kept item (the suggestion has no duplicate_of or attach_to)"),
    "duplicate_target_closed": ("state", "the kept item is closed; a report cannot be attached to it"),
}
BLOCKED_LABELS = {"state": "当前状态不允许", "needs_repro": "还没有复现记录", "no_one_to_ask": "没有可以询问的人",
                  "no_duplicate_target": "没有可归并的条目", "duplicate_target_closed": "要归并到的条目已关闭"}
# Structured reason of an automatic decline, stale archive, or already-implemented closure.
CANNOT_REPRODUCE = "cannot_reproduce"
STALE_SUGGESTION = "stale_suggestion"
ALREADY_IMPLEMENTED = "already_implemented"
REMOTE_CLOSED = "remote_closed"
REMOTE_REASSIGNED = "remote_reassigned"
REMOTE_LABEL = "remote_label"
REMOTE_RECONCILE_REASON_CODES = (REMOTE_CLOSED, REMOTE_REASSIGNED, REMOTE_LABEL)
REASON_CODES = (
    CANNOT_REPRODUCE,
    STALE_SUGGESTION,
    ALREADY_IMPLEMENTED,
    *REMOTE_RECONCILE_REASON_CODES,
)
# How the one automatic repro run of a bug ended. Only `not_reproduced` declines the item.
REPRO_OUTCOMES = ("reproduced", "not_reproduced", "blocked", "failed")
REPRO_WAITING = "waiting"  # the autopilot still has to reproduce it: not put to the owner yet
# Labels of the codes loome sets for a repro that gave no answer; a run's other error codes show as they are.
REPRO_CODE_LABELS = {
    "no_result": "没有留下有效结果", "unclear": "结果没有说明是没复现出来还是没法做", "denied": "运行中有请求被拒绝",
    "timeout": "执行超时", "stopped": "任务已停止", "runner": "执行器出错", "model_not_found": "配置的模型不可用", "spawn_failed": "没能启动执行器",
    "quota_attempts": "额度重试次数用完", "autopilot_off": "自动流程未开启",
    "needs_one_repo": "条目需要指明唯一的仓库", "repo_not_resolvable": "本机找不到对应仓库",
    "attempts_unreadable": "复现尝试记录读不出来", "autopilot_stopped": "自动流程超过一天没有运行",
}
EVIDENCE_SHOWN = 500  # characters of evidence in lists and questions; `show` has all of it
ALL_SUGGESTED_LABEL = "全部按建议"
QUICK_TEXT_MAX = 500  # core/handoff/hitl.py QUICK_TEXT_MAX
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def is_safe_branch_name(name) -> bool:
    """True when `name` is a single safe Git branch name (no globs, `..`, `@{`, `//`, leading `-`/`.`)."""
    if not isinstance(name, str) or not name or len(name) > 128:
        return False
    if any(ch in name for ch in "*?[\\~^: ") or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return False
    if ".." in name or "//" in name or "@{" in name:
        return False
    if name.endswith(("/", ".", ".lock")):
        return False
    if any(not seg or seg.startswith(".") or seg.endswith(".lock") for seg in name.split("/")):
        return False
    return bool(SAFE_BRANCH_RE.fullmatch(name))


class WorkItemError(Exception):
    def __init__(self, message: str, code: str = "invalid", extra: dict | None = None):
        super().__init__(message)
        self.code = code
        self.extra = extra or {}


IntakeError = WorkItemError


# -- private feedback sidecar helpers ----------------------------------------

def split_private_fields(data: dict) -> tuple[dict, dict]:
    """Split a dict into `(clean_work_item_data, private_sidecar_data)`.

    Guarantees none of `PRIVATE_ONLY_FIELDS` ever reach a `work_item` record.
    """
    clean: dict = {}
    private: dict = {}
    for k, v in data.items():
        if k in PRIVATE_ONLY_SET:
            if v is not None:
                private[k] = v
        else:
            clean[k] = v
    return clean, private


def merge_sidecar(wi_data: dict, fb_data: dict | None) -> dict:
    """Return a shallow merged read-only view combining `work_item` and `feedback` sidecar fields."""
    out = dict(wi_data)
    if isinstance(fb_data, dict):
        for k in PRIVATE_ONLY_FIELDS:
            if k in fb_data and fb_data[k] is not None:
                out[k] = fb_data[k]
        for k in SIDECAR_PROVENANCE_FALLBACK_FIELDS:
            if out.get(k) in (None, "", []) and fb_data.get(k) not in (None, "", []):
                val = fb_data[k]
                out[k] = list(val) if isinstance(val, list) else val
    return out


def _sidecar_snapshot(item: dict) -> str:
    snap = {k: item[k] for k in PRIVATE_ONLY_FIELDS if item.get(k) is not None and item.get(k) != []}
    return json.dumps(snap, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _feedback_sidecar_payload(data: dict) -> dict:
    """Keep non-empty private-only fields for writing to a `feedback` sidecar."""
    out: dict = {}
    for k in PRIVATE_ONLY_FIELDS:
        if k in data and data[k] is not None:
            if k in ("reports", "callbacks", "attachments") and data[k] == []:
                continue
            out[k] = data[k]
    return out


def _feedback_ids_from_rec(rec: dict) -> list[str]:
    in_edges = rec.get("links", {}).get("in", [])
    return [
        e["src"] for e in in_edges
        if e.get("rel") == "sources" and isinstance(e.get("src"), str) and e["src"].startswith("fb-")
    ]


def load_feedback_records(db: Data, wi_id_or_rec: str | dict) -> list[dict]:
    """Return all linked private `feedback` records sourcing a `work_item`."""
    if isinstance(wi_id_or_rec, dict) and "links" in wi_id_or_rec:
        rec = wi_id_or_rec
    else:
        wi_ref = wi_id_or_rec["id"] if isinstance(wi_id_or_rec, dict) else wi_id_or_rec
        try:
            rec = db.get(wi_ref)
        except DataError:
            return []
    fb_ids = _feedback_ids_from_rec(rec)
    if not fb_ids:
        return []
    recs = db.get_many(fb_ids)
    return [r for r in recs if isinstance(r, dict) and "error" not in r and r.get("kind") == "feedback"]


def load_feedback_for(db: Data, wi_id_or_rec: str | dict) -> dict | None:
    """Return the primary linked private `feedback` record for a `work_item`, or None."""
    recs = load_feedback_records(db, wi_id_or_rec)
    if not recs:
        return None
    # Prefer the deterministic primary sidecar (carrying wi_id or legacy target_work_item), else oldest/first id.
    wi_id = wi_id_or_rec["id"] if isinstance(wi_id_or_rec, dict) else wi_id_or_rec
    for r in recs:
        fb_data = r.get("data") or {}
        if (fb_data.get("wi_id") or fb_data.get("target_work_item")) == wi_id:
            return r
    return sorted(recs, key=lambda r: r.get("id", ""))[0]


def get_or_create_feedback(db: Data, wi_id: str, title: str, initial: dict | None = None) -> dict:
    """Return the linked private `feedback` sidecar for `wi_id`, creating & linking it if absent."""
    existing = load_feedback_for(db, wi_id)
    if existing is not None:
        return existing
    det_key = json.dumps(["feedback-sidecar", wi_id], ensure_ascii=False, separators=(",", ":"))
    op = "fb-sidecar-" + hashlib.sha256(det_key.encode("utf-8")).hexdigest()[:32]
    payload: dict = {
        "title": (title or wi_id).strip() or wi_id,
        "wi_id": wi_id,
        "updated_at": now(),
    }
    if isinstance(initial, dict):
        for k, v in initial.items():
            if v is not None and k not in ("title", "wi_id"):
                payload[k] = v
    try:
        out = db.add("feedback", payload, op_id=op, key=det_key)
        fb = out["record"]
    except DataError as exc:
        if exc.code != "conflict":
            raise
        existing = load_feedback_for(db, wi_id)
        if existing is not None:
            return existing
        raise
    db.link(fb["id"], "sources", wi_id)
    return fb


def update_feedback(db: Data, wi_id: str, title: str, patch: dict, *, replace: bool = False) -> dict:
    """Update the linked private `feedback` sidecar for `wi_id` (creating it if needed)."""
    fb = load_feedback_for(db, wi_id)
    if fb is None:
        initial = {k: v for k, v in patch.items() if v is not None}
        return get_or_create_feedback(db, wi_id, title, initial=initial)
    for attempt in range(RETRIES):
        cur = db.get(fb["id"])
        cur_data = dict(cur.get("data") or {})
        if replace:
            new_data = {
                "title": (patch.get("title") or cur_data.get("title") or title or wi_id),
                "wi_id": wi_id,
                "updated_at": now(),
            }
            for k in ("requester", "raw_text", "summary", "project", "source"):
                if k in cur_data and k not in patch:
                    new_data[k] = cur_data[k]
            for k, v in patch.items():
                if v is not None and k not in ("title", "wi_id"):
                    new_data[k] = v
        else:
            new_data = {**cur_data, "wi_id": wi_id, "updated_at": now()}
            for k, v in patch.items():
                if v is None:
                    new_data.pop(k, None)
                else:
                    new_data[k] = v
        try:
            res = db.update(fb["id"], new_data, expect_rev=cur["rev"], replace=True)
            return res["record"]
        except DataError as exc:
            if exc.exit_code != 3 or attempt == RETRIES - 1:
                raise
            time.sleep(random.uniform(0.02, 0.1) * (attempt + 1))
    return fb


def adapter_sources(loome_root: Path | None = None) -> tuple[str, ...]:
    """Sources added by adapters, from adapters/*/intake/channel.json."""
    found = []
    base = Path(loome_root or LOOME_ROOT)
    for path in sorted((base / "adapters").glob("*/intake/channel.json")):
        try:
            source = json.loads(path.read_text(encoding="utf-8")).get("source")
        except (OSError, ValueError):
            continue
        if isinstance(source, str) and source and source not in found:
            found.append(source)
    return tuple(found)


def discover_collectors(loome_root: Path | None = None) -> tuple[dict[str, dict], list[str]]:
    """Discover intake collectors declared in `adapters/*/intake/channel.json`."""
    base = Path(loome_root or LOOME_ROOT)
    adapters_dir = base / "adapters"
    collectors: dict[str, dict] = {}
    warnings: list[str] = []
    if adapters_dir.is_symlink() or not adapters_dir.is_dir():
        return collectors, warnings
    for path in sorted(adapters_dir.glob("*/intake/channel.json")):
        adapter_dir = path.parent.parent
        intake_dir = path.parent
        if adapter_dir.is_symlink() or intake_dir.is_symlink() or path.is_symlink():
            warnings.append(f"skipped symlinked intake channel declaration: {path}")
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            warnings.append(f"unreadable intake channel {path}: {exc}")
            continue
        if not isinstance(data, dict):
            continue
        source = data.get("source")
        collector = data.get("collector")
        if collector is None:
            continue
        if not isinstance(source, str) or not source.strip():
            warnings.append(f"intake channel {path} declares collector without a valid source")
            continue
        source = source.strip()
        if not isinstance(collector, str) or not collector.strip():
            warnings.append(f"intake channel {path} has invalid collector declaration")
            continue
        try:
            resolved = callbacks_mod.resolve_intake_collector_path(
                adapter_dir.name, collector, loome_root=base,
            )
        except callbacks_mod.CallbackError as exc:
            warnings.append(f"rejected collector for source {source!r}: {exc}")
            continue
        collectors[source] = {
            "source": source,
            "adapter": adapter_dir.name,
            "collector": collector,
            "path": resolved,
        }
    return collectors, warnings


def sources() -> tuple[str, ...]:
    return CORE_SOURCES + tuple(s for s in adapter_sources() if s not in CORE_SOURCES)


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def iso_time(value: str, flag: str, end_of_day: bool = False) -> str:
    """Parse ISO input. Tz-aware values normalize to UTC so machines in different timezones
    produce identical version hashes; naive dates keep local timezone (23:59:59 when end_of_day).
    """
    try:
        t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise WorkItemError(f"{flag} is not an ISO time: {value!r}")
    if t.tzinfo is not None:
        return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
    if end_of_day and len(value) == 10:
        t = t.replace(hour=23, minute=59, second=59)
    return t.astimezone().isoformat(timespec="seconds")


def _iso_epoch(value: str | None, default: float) -> float:
    if not value:
        return default
    try:
        t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.astimezone()
        return t.timestamp()
    except ValueError:
        return default


# -- rules -------------------------------------------------------------------

def _validate_str_list(value, desc: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise WorkItemError(f"{desc} must be a list of non-empty strings")
    return list(value)


def _resolve_trusted_requesters_path(raw_path: str, rules_dir: Path) -> Path:
    p = Path(raw_path.strip()).expanduser()
    if p.is_absolute():
        if p.is_symlink():
            raise WorkItemError(f"trusted_requesters_file {p} must not be a symlink")
        return p
    cur = rules_dir
    for part in p.parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if part != ".." and cur.is_symlink():
            raise WorkItemError(f"trusted_requesters_file {cur} must not be a symlink")
    return cur


def _load_trusted_requesters_file(raw_path, rules_path: Path) -> list[str]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise WorkItemError(f"trusted_requesters_file in {rules_path} must be a non-empty string")
    wl_path = _resolve_trusted_requesters_path(raw_path, rules_path.parent)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(wl_path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise WorkItemError(f"trusted_requesters_file {wl_path} must not be a symlink")
        if exc.errno == errno.ENOENT:
            raise WorkItemError(f"trusted_requesters_file {wl_path} does not exist")
        raise WorkItemError(f"cannot read trusted_requesters_file {wl_path}: {exc}")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise WorkItemError(f"trusted_requesters_file {wl_path} must be a regular file")
    except Exception:
        os.close(fd)
        raise
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            wl_data = json.loads(fh.read())
    except (OSError, UnicodeDecodeError) as exc:
        raise WorkItemError(f"cannot read trusted_requesters_file {wl_path}: {exc}")
    except ValueError as exc:
        raise WorkItemError(f"trusted_requesters_file {wl_path} is not valid JSON: {exc}")
    if not isinstance(wl_data, dict):
        raise WorkItemError(f"trusted_requesters_file {wl_path} must be a JSON object")
    sv = wl_data.get("schema_version")
    if type(sv) is not int or sv != 1:
        raise WorkItemError(f"unsupported trusted_requesters_file schema_version in {wl_path}")
    return _validate_str_list(
        wl_data.get("requesters"),
        f"trusted_requesters_file {wl_path} 'requesters'",
    )


def load_actor_aliases(rules: dict | None = None) -> dict[str, str]:
    """Load canonical actor username aliases from rules or env config (`loome-env`)."""
    out: dict[str, str] = {}
    if isinstance(rules, dict) and isinstance(rules.get("actor_aliases"), dict):
        for k, v in rules["actor_aliases"].items():
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                out[k.strip()] = v.strip()
    return out


def _validate_rule_list(raw_rules, path: Path | str, *, layer: str = "project") -> list[dict]:
    if not isinstance(raw_rules, list):
        raise WorkItemError(f"rules in {path} must be a list")
    out: list[dict] = []
    for r in raw_rules:
        if not isinstance(r, dict):
            raise WorkItemError(f"each rule in {path} must be a JSON object")
        when = r.get("when")
        if "id" not in r or not isinstance(when, dict) or not when:
            raise WorkItemError(f"rule needs an id and a non-empty when: {r!r}")
        for key, wanted in when.items():
            if key not in CONDITIONS:
                raise WorkItemError(f"rule {r['id']}: unknown condition {key!r}")
            if not isinstance(wanted, list) or not wanted or not all(isinstance(w, str) and w for w in wanted):
                raise WorkItemError(f"rule {r['id']}: condition {key!r} must be a non-empty list of strings")
        raw_then = r.get("then")
        if raw_then is None:
            then = {}
        elif isinstance(raw_then, dict):
            then = raw_then
        else:
            raise WorkItemError(f"rule {r['id']}: 'then' must be a JSON object")
        p = then.get("priority")
        if p is not None and p not in PRIORITIES:
            raise WorkItemError(f"rule {r['id']}: bad priority {p!r}")
        action = then.get("action")
        if action is not None and action not in RULE_ACTIONS:
            raise WorkItemError(f"rule {r['id']}: bad action {action!r}; expected: {', '.join(RULE_ACTIONS)}")
        copied = dict(r)
        copied.setdefault("_layer", layer)
        out.append(copied)
    return out


def load_rules(path: Path | None, *, env_rules: dict | None = None) -> dict | None:
    if not path:
        return merge_rules(env_rules, None) if env_rules else None
    rules_path = Path(path)
    try:
        rules = json.loads(rules_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise WorkItemError(f"cannot read rules {path}: {exc}")
    except ValueError as exc:
        raise WorkItemError(f"rules {path} is not valid JSON: {exc}")
    if not isinstance(rules, dict):
        raise WorkItemError(f"rules {path} must be a JSON object")
    sv = rules.get("schema_version")
    if type(sv) is not int or sv not in (1, 2):
        raise WorkItemError(f"unsupported rules schema_version in {path}")
    has_trusted = "trusted_requesters" in rules
    has_trusted_file = "trusted_requesters_file" in rules
    inline_trusted = (
        _validate_str_list(rules["trusted_requesters"], f"trusted_requesters in {path}")
        if has_trusted else []
    )
    file_trusted = (
        _load_trusted_requesters_file(rules["trusted_requesters_file"], rules_path)
        if has_trusted_file else []
    )
    if has_trusted or has_trusted_file:
        rules["trusted_requesters"] = list(dict.fromkeys([*inline_trusted, *file_trusted]))
    if "actor_aliases" in rules:
        if not isinstance(rules["actor_aliases"], dict) or not all(
            isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
            for k, v in rules["actor_aliases"].items()
        ):
            raise WorkItemError(f"actor_aliases in {path} must be a JSON object of non-empty string pairs")
    rules["rules"] = _validate_rule_list(rules.get("rules", []), path, layer="project")
    if rules.get("default_priority", "P2") not in PRIORITIES:
        raise WorkItemError(f"bad default_priority {rules.get('default_priority')!r}")
    return merge_rules(env_rules, rules) if env_rules else rules


def merge_rules(env_rules: dict | None, project_rules: dict | None) -> dict | None:
    """Combine Layer-1 `loome-env` guardrail rules (evaluated first) with Layer-2 Space rules."""
    if not env_rules:
        return project_rules
    if not project_rules:
        return dict(env_rules)
    merged = dict(project_rules)
    env_sv = env_rules.get("schema_version", 2)
    proj_sv = project_rules.get("schema_version", 1)
    # Track per-rule schema_version so legacy v1 rules keep `when.project` -> repos semantics.
    env_list = [
        {**r, "_layer": "env", "_schema_version": r.get("_schema_version", env_sv)}
        for r in env_rules.get("rules", [])
    ]
    proj_list = [
        {**r, "_layer": "project", "_schema_version": r.get("_schema_version", proj_sv)}
        for r in project_rules.get("rules", [])
    ]
    merged["rules"] = [*env_list, *proj_list]
    if env_rules.get("owner"):
        merged["owner"] = env_rules["owner"]
    aliases: dict[str, str] = {}
    for src in (project_rules.get("actor_aliases"), env_rules.get("actor_aliases")):
        if isinstance(src, dict):
            aliases.update(src)
    if aliases:
        merged["actor_aliases"] = aliases
    env_trusted = env_rules.get("trusted_requesters")
    proj_trusted = project_rules.get("trusted_requesters")
    if isinstance(env_trusted, (list, tuple)) or isinstance(proj_trusted, (list, tuple)):
        combined = [
            *(env_trusted if isinstance(env_trusted, (list, tuple)) else ()),
            *(proj_trusted if isinstance(proj_trusted, (list, tuple)) else ()),
        ]
        merged["trusted_requesters"] = list(dict.fromkeys(combined))
    return merged


def load_env_rules(env_rules_path: Path | None, *, required: bool = False) -> dict | None:
    """Load Layer-1 `loome-env` guardrail rules; returns None if optional and missing."""
    if not env_rules_path:
        return None
    path = Path(env_rules_path)
    if not path.is_file():
        if required:
            raise WorkItemError(f"cannot read env rules {path}: file not found")
        return None
    loaded = load_rules(path)
    if loaded:
        for r in loaded.get("rules", []):
            r["_layer"] = "env"
    return loaded


def _expand_wanted(wanted: list[str], owner: str | None,
                   trusted_requesters: list[str] | tuple[str, ...] | None) -> list[str]:
    expanded: list[str] = []
    for w in wanted:
        if w == "$owner":
            if owner:
                expanded.append(owner)
        elif w == "$trusted_requesters":
            if isinstance(trusted_requesters, (list, tuple)):
                for entry in trusted_requesters:
                    if entry == "$owner":
                        if owner:
                            expanded.append(owner)
                    elif isinstance(entry, str) and entry:
                        expanded.append(entry)
        elif w:
            expanded.append(w)
    return expanded


def _has_external_origin(channel_origin) -> bool:
    """True when `channel_origin` identifies an external channel or actor rather than direct owner entry."""
    if not isinstance(channel_origin, dict):
        return False
    adapter = channel_origin.get("adapter")
    if isinstance(adapter, str) and adapter.strip() and adapter.strip() != "manual":
        return True
    for key in ("actor_id", "display_name", "actor_slug"):
        val = channel_origin.get(key)
        if isinstance(val, str) and val.strip():
            return True
    return False


def _effective_requester(
    item: dict,
    owner: str | None,
    *,
    aliases: dict[str, str] | None = None,
) -> str | None:
    """Resolve `requester` for rule matching.

    Explicit `requester` always wins. For `source == "manual"` items without `requester`
    and without an external `channel_origin`, a creator `history[0]["by"] == owner`
    identifies an owner-raised item (D-aa8ca6fc), while agent-recorded follow-ups
    (`by == "agent"`, etc.) and promoted external channel inputs keep no requester.
    """
    requester = item.get("requester")
    if isinstance(requester, str) and requester.strip():
        return store_model.normalize_actor(requester, aliases)
    clean_owner = store_model.normalize_actor(owner, aliases)
    if clean_owner and store_model.normalize_source(item.get("source")) == "manual" and not _has_external_origin(item.get("channel_origin")):
        history = item.get("history")
        if isinstance(history, list) and history and isinstance(history[0], dict):
            creator_by = history[0].get("by")
            if isinstance(creator_by, str) and store_model.normalize_actor(creator_by, aliases) == clean_owner:
                return clean_owner
    return None


def rule_matches(rule: dict, item: dict, owner: str | None,
                 trusted_requesters: list[str] | tuple[str, ...] | None = None,
                 *,
                 schema_version: int = 1,
                 aliases: dict[str, str] | None = None) -> bool:
    eff_sv = rule.get("_schema_version", schema_version)
    norm_owner = store_model.normalize_actor(owner, aliases)
    norm_trusted = (
        [store_model.normalize_actor(t, aliases) or t for t in trusted_requesters]
        if trusted_requesters is not None and not isinstance(trusted_requesters, (str, bytes)) else None
    )
    for key, wanted in rule["when"].items():
        if key == "text_any":
            text = f"{item.get('title', '')}\n{item.get('summary', '')}".lower()
            if not any(w.lower() in text for w in wanted):
                return False
            continue
        expanded = _expand_wanted(wanted, norm_owner, norm_trusted)
        if not expanded:
            return False
        if key == "space":
            if not any(store_model.matches_project(item, w, allow_unscoped=False) for w in expanded):
                return False
            continue
        if key == "project":
            if eff_sv >= 2:
                if not any(store_model.matches_project(item, w, allow_unscoped=False) for w in expanded):
                    return False
                continue
            # Legacy v1 rule-file compatibility: `when.project` matched `item["repos"]`.
            value = [store_model.parse_repo_ref(r)[0] for r in (item.get("repos") or [])]
            expanded = [store_model.parse_repo_ref(v)[0] for v in expanded]
        elif key == "repo":
            value = [store_model.parse_repo_ref(r)[0] for r in (item.get("repos") or [])]
            expanded = [store_model.parse_repo_ref(v)[0] for v in expanded]
        elif key == "lane":
            value = item.get("lane") or "delivery"
        elif key in ("type", "kind"):
            value = item.get("type") or item.get("kind")
        elif key == "requester":
            value = _effective_requester(item, norm_owner, aliases=aliases)
            expanded = [store_model.normalize_actor(v, aliases) or v for v in expanded]
        elif key == "assignee":
            value = store_model.normalize_actor(item.get("assignee"), aliases)
            expanded = [store_model.normalize_actor(v, aliases) or v for v in expanded]
        elif key == "source":
            value = store_model.normalize_source(item.get("source"))
            expanded = [store_model.normalize_source(v) or v for v in expanded]
        else:
            value = item.get(key)
        values = value if isinstance(value, list) else [value]
        if not any(v in expanded for v in values if v):
            return False
    return True


def apply_rules(item: dict, rules: dict | None, *, at: str | None = None) -> str | None:
    """Auto-accept an `intake` item if a rule matches. Returns the matched rule id or None.

    Two-layer evaluation: Layer-1 `loome-env` guardrails and explicit `triage` /
    `block_auto_start` guardrail rules are evaluated before permissive Space rules.
    A bug without a reproduction is not accepted: the match is kept as `rule_match`
    (persisted on the private `feedback` sidecar) and applied when `repro` records one.
    """
    if not rules or item["status"] != "intake" or item.get("bucket") == "suggestion":
        return None
    if (item.get("origin_source") == "autopilot:cleanup_followup"
            or item.get("stale_decision")
            or item.get("suspected_done")):
        return None
    if isinstance(item.get("rule_match"), dict) and item["rule_match"].get("by"):
        return None
    owner = rules.get("owner")
    aliases = load_actor_aliases(rules)
    sv = rules.get("schema_version", 1)
    raw_trusted = rules.get("trusted_requesters")
    trusted = list(dict.fromkeys(raw_trusted)) if isinstance(raw_trusted, (list, tuple)) else None
    all_rules = rules.get("rules", [])
    triage_rules = [r for r in all_rules if (r.get("then") or {}).get("action") == "triage"]
    block_rules = [r for r in all_rules if (r.get("then") or {}).get("action") == "block_auto_start"]
    accept_rules = [
        r for r in all_rules if (r.get("then") or {}).get("action") not in ("triage", "block_auto_start")
    ]
    ordered = [*triage_rules, *block_rules, *accept_rules]
    auto_start_blocked = False
    for rule in ordered:
        if not rule_matches(rule, item, owner, trusted_requesters=trusted, schema_version=sv, aliases=aliases):
            continue
        then = rule.get("then") or {}
        action = then.get("action")
        if action == "triage":
            pending = {"rule": rule["id"], "action": "triage", "auto_start": False}
            if item.get("rule_match") != pending:
                item["rule_match"] = pending
                item["history"].append({
                    "at": at or now(),
                    "by": f"rule:{rule['id']}",
                    "state": "intake",
                    "reason": f"matched guardrail rule {rule['id']}; kept in intake for triage",
                })
            return None
        if action == "block_auto_start":
            auto_start_blocked = True
            continue
        priority = then.get("priority") or item.get("priority") or rules.get("default_priority", "P2")
        auto = False if auto_start_blocked else bool(then.get("auto_start", False))
        if (item.get("type") or item.get("kind")) == "bug" and not item.get("repro"):
            pending = {"rule": rule["id"], "priority": priority, "auto_start": auto}
            if item.get("rule_match") != pending:
                item["rule_match"] = pending
                item["history"].append({"at": at or now(), "by": f"rule:{rule['id']}", "state": "intake",
                                        "reason": f"matched rule {rule['id']}; waiting for a reproduction"})
            return None
        item.pop("rule_match", None)
        transition(item, "ready", f"rule:{rule['id']}", at=at, priority=priority, auto_start=auto,
                   reason=f"matched rule {rule['id']}")
        return rule["id"]
    return None


# -- item state ----------------------------------------------------------------

def transition(item: dict, state: str, by: str, *, at: str | None = None, **fields) -> None:
    entry = {"at": at or now(), "by": by, "state": state}
    # Clear the old state's fields first, so values given for the new state survive.
    if item["status"] in ("deferred", "needs_info") and state != item["status"]:
        item.pop("revisit_at", None)
    if item["status"] == "needs_info" and state != "needs_info":
        item.pop("waiting_on", None)
    for k, v in fields.items():
        if v is not None:
            entry[k] = v
            if k not in ("reason", "cleared_trigger", "from_queue_repro"):
                item[k] = v
    item["status"] = state
    item["updated_at"] = entry["at"]
    if state == "in_progress":
        item["started_at"] = entry["at"]
    elif state == "done":
        item["done_at"] = entry["at"]
    elif state == "archived":
        item["archived_at"] = entry["at"]
    elif state != "intake":
        item["decided_at"] = entry["at"]
    item["history"].append(entry)


def normalize(rec: dict, fb_data: dict | None = None) -> tuple[dict, int]:
    """Record view -> (merged work_item dict with status/type/history + sidecar fields, rev)."""
    item = dict(rec["data"])
    state = item.pop("state", None)
    raw_status = item.get("status") or state or "intake"
    item["status"] = LEGACY_STATE.get(raw_status, raw_status)
    raw_type = item.get("type") or item.pop("kind", None) or DEFAULT_TYPE
    item["type"] = raw_type
    if "history" not in item:
        item["history"] = list(item.pop("intake_history", []))
    else:
        item.pop("intake_history", None)
    raw_bucket = item.get("bucket")
    if raw_bucket not in BUCKETS:
        item["bucket"] = "telemetry" if item.get("source") == "telemetry" else DEFAULT_BUCKET
    item.setdefault("repos", [])
    item.setdefault("links", [])
    item.setdefault(
        "visibility",
        "private"
        if (store_model.matches_project(item, store_model.PERSONAL_SPACE, allow_unscoped=False)
            or item["status"] in ("intake", "needs_info", "deferred", "declined", "duplicate")
            or item.get("bucket") in ("telemetry", "suggestion"))
        else "shared",
    )
    # Merge private-only fields and missing provenance fallback fields from the linked feedback
    # sidecar into the in-memory view. Track fallback keys on shared items so `stored()` never
    # leaks them back onto the shared `work_item` record on save.
    fb_filled: dict = {}
    if isinstance(fb_data, dict):
        for k in PRIVATE_ONLY_FIELDS:
            if k in fb_data and fb_data[k] is not None:
                item[k] = fb_data[k]
        for k in SIDECAR_PROVENANCE_FALLBACK_FIELDS:
            if item.get(k) in (None, "", []) and fb_data.get(k) not in (None, "", []):
                val = fb_data[k]
                copied = list(val) if isinstance(val, list) else val
                item[k] = copied
                if item.get("visibility") == "shared":
                    fb_filled[k] = list(val) if isinstance(val, list) else val
    item.setdefault("reports", [])
    item.setdefault("callbacks", [])
    item.setdefault("attachments", [])
    item["_id"], item["_alias"] = rec["id"], rec["alias"]
    item["_numbers"] = numbers(rec)
    item["_fb_orig"] = _sidecar_snapshot(item)
    if fb_filled:
        item["_fb_filled"] = fb_filled
    return item, rec["rev"]


def portable(path: Path, root: Path | None) -> str:
    """Paths kept in shared records: relative to the repo root when inside it, else `~/…`."""
    p = Path(path).resolve()
    for base, prefix in ((root, ""), (Path.home(), "~/")):
        if base:
            try:
                return prefix + str(p.relative_to(Path(base).resolve()))
            except ValueError:
                pass
    return str(p)


def stored(item: dict) -> dict:
    """Strip internal `_` keys, private-only sidecar fields, and unmodified sidecar fallbacks on shared work_items."""
    fb_filled = item.get("_fb_filled") if item.get("visibility") == "shared" else None
    out: dict = {}
    for k, v in item.items():
        if k.startswith("_") or k in PRIVATE_ONLY_SET:
            continue
        if fb_filled and k in fb_filled and v == fb_filled[k]:
            continue
        out[k] = v
    return out


def ident(item: dict) -> dict:
    """The keys that name an item in an output: the user's number first, when it has one."""
    return {**item.get("_numbers", {}), "id": item["_id"], "alias": item["_alias"]}


def fingerprint(item: dict) -> str:
    """Content fingerprint of what a preprocess result was based on.

    Covers the text and facts that change what a person would conclude: title, summary,
    type, repos, links, the number of reports and `seen` entries, and regressions.
    Status, priority and other decision fields are left out on purpose: deciding an item
    must not make its preprocess result stale.
    """
    regressions = sum(1 for h in item.get("history") or [] if h.get("event") == "regressed")
    basis = {
        "title": item.get("title") or "", "summary": item.get("summary") or "",
        "type": item.get("type") or item.get("kind"),
        "repos": sorted(item.get("repos") or []), "links": list(item.get("links") or []),
        "reports": len(item.get("reports") or []), "seen": len(item.get("seen") or []),
        "regressed_from": item.get("regressed_from"), "regressions": regressions,
    }
    att_keys = sorted(
        (a.get("source_url")
         or (f"{a.get('project_path')}/{a.get('secret')}/{a.get('name')}" if a.get("secret") else "")
         or a.get("sha256")
         or a.get("name")
         or "")
        for a in (item.get("attachments") or []) if isinstance(a, dict)
    )
    if att_keys:
        basis["attachments"] = att_keys
    if item.get("prep_epoch"):
        basis["prep_epoch"] = int(item["prep_epoch"])
    text = json.dumps(basis, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def prep_state(item: dict) -> str:
    """none (no prep), fresh (prep matches the current fingerprint) or stale."""
    prep = item.get("prep")
    if not isinstance(prep, dict):
        return "none"
    return "fresh" if prep.get("basis") == fingerprint(item) else "stale"


def prep_kind(item: dict) -> str:
    """What the processor does with an item, from its type alone."""
    return {"chore": "digest_only", "bug": "bug"}.get(item.get("type") or item.get("kind"), "feature")


def owner_related(item: dict, owner: str) -> bool:
    if owner in (item.get("requester"), item.get("assignee")):
        return True
    return item.get("source") == "manual" and not item.get("requester")


def blocked_code(item: dict, decision: str, *, kind: str | None = None, repro: bool = False,
                 waiting_on: str | None = None, target: bool = False, target_closed: bool = False) -> str | None:
    """Why `decision` would be refused on `item` right now (a key of BLOCKED), or None.

    The one precondition check behind `decide`, `prep-apply` and the choices `push` offers. `kind` is a
    suggested type correction; `repro` and `waiting_on` are what the command itself brings along."""
    if decision not in DECIDABLE.get(item["status"], ()):
        return "state"
    if decision == "accept" and "bug" in (item.get("type") or item.get("kind"), kind) and not (repro or item.get("repro")):
        return "needs_repro"
    if decision == "needs_info" and not (waiting_on or who_to_ask(item)):
        return "no_one_to_ask"
    if decision == "duplicate" and not target:
        return "no_duplicate_target"
    if decision == "duplicate" and target_closed:
        return "duplicate_target_closed"
    return None


def check_decision(item: dict, decision: str, **kw) -> None:
    """Raise the error for a blocked decision; its code is in the error's `blocked`."""
    code = blocked_code(item, decision, **kw)
    if code == "state":
        raise WorkItemError(f"{label(ident(item))} is {item['status']}; cannot {decision}", "state", {"blocked": code})
    if code:
        raise WorkItemError(BLOCKED[code][1], BLOCKED[code][0], {"blocked": code})


def missing_inputs(decision: str, priority: str | None, reason: str | None, *, asked: bool = False) -> list[str]:
    """What an answer must still bring along: `accept` needs a priority, every other decision a reason.
    `asked`: the item waits for answers (`open_questions`), so an accept needs them too, as its reason."""
    if decision == "accept":
        return ([] if priority else ["priority"]) + (["reason"] if asked and not reason else [])
    return [] if reason else ["reason"]


def _decided_priority(item: dict) -> str | None:
    """The priority a ready item already has: accepting it again need not name one."""
    return item.get("priority") if item["status"] == "ready" else None


def who_to_ask(item: dict) -> str | None:
    return item.get("requester") or item.get("waiting_on")


def fresh_digest(item: dict) -> dict:
    return ((item.get("prep") or {}).get("digest") or {}) if prep_state(item) == "fresh" else {}


def needs_repro(item: dict) -> bool:
    """A bug (by its type or by the suggested correction) that cannot be accepted for want of a reproduction."""
    dig = fresh_digest(item)
    return "bug" in (item.get("type") or item.get("kind"), dig.get("type") or dig.get("kind")) and not item.get("repro")


def awaiting_repro(item: dict) -> bool:
    """An undecided work bug whose one automatic repro attempt has no result yet."""
    return (item["status"] in ("intake", "needs_info") and (item.get("bucket") or DEFAULT_BUCKET) == "work"
            and needs_repro(item) and not item.get("repro_attempt"))


def _has_queued_repro_after_prep(item: dict) -> bool:
    """True when the owner ran `--queue-repro` after the latest `prep_recorded` history entry."""
    last_prep = _last_prep(item)
    if last_prep < 0:
        return False
    later = (item.get("history") or [])[last_prep + 1:]
    return any(isinstance(h, dict) and h.get("event") == "queued_for_repro" for h in later)


def is_agent_auto_handled(
    item: dict,
    *,
    repro_cannot: Callable[[dict], str | None] | None = None,
    escalated_ids: set[str] | None = None,
    gated: bool | None = None,
) -> bool:
    """True when an `intake` work item is currently owned by the automatic agent pipeline
    (rule_match.auto_start or owner --queue-repro bug awaiting agent prep/repro) and does not
    require an owner decision right now (D-be0a6300).

    Returns False — surfacing the item back into owner triage/decision views — whenever:
    - the item has active gating conditions (`trigger`, `depends_on`, `pre_release`, future `revisit_at`);
    - repro already completed or failed/blocked (`repro_attempt` or `repro` present);
    - fresh `prep` produced open owner `questions` not yet answered or queued-for-repro by a person;
    - an unresolved escalated failure exists for this item (`escalated_ids`); or
    - `repro_cannot(item)` reports the autopilot cannot proceed (`autopilot_off`, `repo_not_resolvable`, etc.).
    """
    if item.get("status") != "intake":
        return False
    if (item.get("bucket") or DEFAULT_BUCKET) != DEFAULT_BUCKET:
        return False
    if gated is True or (gated is None and bool(gating_reasons(item))):
        return False
    rm = item.get("rule_match")
    if not isinstance(rm, dict) or not (rm.get("auto_start") is True or bool(rm.get("by"))):
        return False
    if not awaiting_repro(item):
        return False
    if (prep_state(item) == "fresh" and bool((item.get("prep") or {}).get("questions"))
            and not decided_after_prep(item) and not _has_queued_repro_after_prep(item)):
        return False
    if escalated_ids:
        nums = item.get("_numbers") if isinstance(item.get("_numbers"), dict) else {}
        keys = {
            item.get("_id"), item.get("id"), item.get("_alias"), item.get("alias"),
            item.get("number"), item.get("full_number"), nums.get("number"), nums.get("full_number"),
        } - {None, ""}
        if keys & escalated_ids:
            return False
    if repro_cannot is not None and repro_cannot(item):
        return False
    return True


def repro_view(item: dict, cannot: Callable[[dict], str | None] | None = None) -> dict | None:
    """Where a bug's reproduction stands: `state` is `recorded`, `waiting`, an outcome of REPRO_OUTCOMES or
    `not_attempted` (with the `code` `cannot` gave); None for anything that needs no reproduction."""
    if item.get("repro"):
        got, state = item["repro"], "recorded"
    elif not needs_repro(item):
        return None
    elif item.get("repro_attempt"):
        got, state = item["repro_attempt"], item["repro_attempt"]["outcome"]
    else:
        code = cannot(item) if cannot else None
        return {"state": "not_attempted", "code": code} if code else {"state": REPRO_WAITING}
    out = {"state": state, **{k: got[k] for k in ("code", "needs", "evidence", "environment", "commit", "run_id", "at")
                              if got.get(k)}}
    if out.get("evidence"):
        out["evidence"] = clip(out["evidence"])
    return out


def clip(text: str, limit: int = EVIDENCE_SHOWN) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def reopen_command(ref: dict) -> str:
    """The plain command that reopens an auto-declined bug and allows one more repro attempt."""
    return f'delivery.py work-item edit {label(ref)} --review --note "<new information>" --by <who>'


def processor_config(raw) -> dict:
    """Validate `delivery.intake_processor` and fill the defaults; a bad value is a usage error."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise WorkItemError("delivery.intake_processor must be an object", "usage")
    unknown = sorted(set(raw) - {"push"})
    if unknown:
        raise WorkItemError(f"delivery.intake_processor: unknown keys: {', '.join(unknown)}", "usage")
    push_raw = raw.get("push")
    if push_raw is None:
        push_raw = {}
    if not isinstance(push_raw, dict):
        raise WorkItemError("delivery.intake_processor.push must be an object", "usage")
    unknown = sorted(set(push_raw) - set(PUSH_DEFAULTS))
    if unknown:
        raise WorkItemError(f"delivery.intake_processor.push: unknown keys: {', '.join(unknown)}", "usage")
    push = {**PUSH_DEFAULTS, **push_raw}
    if not (isinstance(push["times"], list) and push["times"]
            and all(isinstance(t, str) and _HHMM.match(t) for t in push["times"])):
        raise WorkItemError("delivery.intake_processor.push.times must be a non-empty list of HH:MM strings",
                          "usage")
    push["times"] = list(push["times"])
    if not isinstance(push["weekdays_only"], bool):
        raise WorkItemError("delivery.intake_processor.push.weekdays_only must be true or false", "usage")
    return {"push": push}


def prep_suggestion(item: dict) -> dict:
    """The digest's suggested decision, priority and reason (each may be None)."""
    digest = (item.get("prep") or {}).get("digest") or {}
    return {"decision": digest.get("decision"), "priority": digest.get("priority"),
            "reason": digest.get("reason")}


def decided_after_prep(item: dict) -> bool:
    """True when a state change (a decision or a reopening) came after the latest `prep-record`.

    Such an item has been answered (or changed) since it was processed; it is offered again only
    after it is processed again.
    """
    last_prep = last_state = -1
    for i, entry in enumerate(item.get("history") or []):
        if entry.get("event") == "prep_recorded":
            last_prep = i
        elif _decides(entry):
            last_state = i
    return last_state > last_prep >= 0


def _decides(entry: dict) -> bool:
    """Whether a history entry changed the item's state; a recorded reproduction or a rule that waits for
    one decides nothing."""
    return bool(entry.get("state")) and "repro" not in entry and not (
        entry["state"] in ("intake", "new") and str(entry.get("by")).startswith("rule:"))


def repro_basis(item: dict) -> str:
    """What a repro run was started on: the item's content and every decision taken on it so far. A run
    declines a bug only while this is unchanged."""
    decisions = sum(1 for h in item.get("history") or [] if _decides(h))
    return f"{fingerprint(item)}:{item['status']}:{decisions}"


def _last_prep(item: dict) -> int:
    return max((i for i, h in enumerate(item.get("history") or []) if h.get("event") == "prep_recorded"), default=-1)


def open_questions(item: dict) -> list[str]:
    """The questions a ready auto-start item must have answered before work starts (D-45bb8c5c): its
    prep asks the owner something, suggests no decision, and no person has decided the item since. A rule
    or an agent that accepts the item answers nothing. Read from fields only, never from what a text says."""
    prep = item.get("prep") if isinstance(item.get("prep"), dict) else {}
    if item["status"] != "ready" or item.get("auto_start") is not True or not prep.get("questions"):
        return []
    if (prep.get("digest") or {}).get("decision") or _answer_entry(item):
        return []
    return list(prep["questions"])


def _answer_entry(item: dict) -> dict | None:
    """The latest decision a person took after the latest prep."""
    later = (item.get("history") or [])[_last_prep(item) + 1:]
    queued_after_prep = any(h.get("event") == "queued_for_repro" for h in later)
    return next((h for h in reversed(later) if h.get("state") in ("ready", "accepted") and _decides(h)
                 and not str(h.get("by")).startswith(("rule:", "agent:"))
                 and (not h.get("from_queue_repro") or queued_after_prep)), None)


def owner_answers(item: dict) -> str | None:
    """The prep's questions with what the owner said when accepting the item, for the run that does the work."""
    questions = (item.get("prep") or {}).get("questions") or []
    reason = (_answer_entry(item) or {}).get("reason")
    if not questions or not reason:
        return None
    return "\n".join(["Asked before the start:", *(f"{i}. {_one_line(q)}" for i, q in enumerate(questions, 1)),
                      f"The owner answered: {reason}"])


def _one_line(text) -> str:
    return " ".join(str(text or "").split())


def run_text(text) -> str:
    """Text a repro run wrote, as one line that makes no link, image or code span in a card."""
    return _one_line(text).replace("`", "'").replace("](", "] (").replace("<", "‹")


def _suggestion_text(row: dict) -> str:
    sug, offer = row["prep"]["digest"], row["offer"]
    if not sug.get("decision"):
        return "无建议"
    shown = PUSH_DECISION_LABELS[sug["decision"]] + (f" {sug['priority']}" if sug.get("priority") else "")
    if offer["recommended"]:
        return f"建议 {shown}"
    return f"原建议 {shown}，现在不能选（{BLOCKED_LABELS[offer['blocked'][sug['decision']]]}）"


def _repro_lines(row: dict) -> list[str]:
    """What the owner needs to know about a bug's reproduction."""
    repro = row.get("repro")
    if not repro:
        return []
    code, evidence = repro.get("code"), run_text(repro.get("evidence"))
    why = REPRO_CODE_LABELS.get(code, code)
    if repro["state"] == "recorded":
        return [f"复现：已复现。{evidence}"]
    if repro["state"] == "not_attempted":
        return [f"复现：没有自动复现（{why}）"]
    if repro["state"] == "waiting":
        return ["复现：等待自动复现"]
    text = {"blocked": f"自动复现做不了，缺少：{run_text(repro.get('needs'))}",
            "not_reproduced": "自动复现没有复现出来；运行期间条目有变化（或不清楚开始时的内容），所以没有自动拒绝",
            "failed": f"自动复现没有得出结论（{why}）"}[repro["state"]]
    return [f"复现：{text}" + (f"。运行记录：{evidence}" if evidence else ""),
            f"补充信息后可再自动复现一次：`{reopen_command(row)}`"]


def overview_title(count: int) -> str:
    return f"待决定工作项：{count} 条"


def overview_body(rows: list[dict]) -> str:
    """One line per pending item (number or alias, title, suggestion), built from structural fields only."""
    return "\n".join(f"{label(r)} {_one_line(r.get('title'))} — {_suggestion_text(r)}" for r in rows)


OVERVIEW_REFS = 10  # items named in a one-line summary; the count covers all


def declined_title(count: int) -> str:
    return f"无法复现，已自动拒绝 {count} 条 bug"


def _refs_text(items: list[dict]) -> str:
    return "、".join(label(i) for i in items[:OVERVIEW_REFS]) + (" 等" if len(items) > OVERVIEW_REFS else "")


def auto_declined_line(new: list[dict], total: int) -> str:
    """The overview's line about bugs declined since the last overview because they could not be reproduced."""
    return (f"无法复现，已自动拒绝：新增 {len(new)} 条（{_refs_text(new)}），共 {total} 条。"
            f"查看：`delivery.py work-item list --reason-code {CANNOT_REPRODUCE}`；"
            "重开并再复现一次：`delivery.py work-item edit <编号> --review --note \"<新信息>\" --by <谁>`")


def waiting_repro_line(held: list[dict]) -> str:
    return f"等待自动复现，暂不需要你决定：{len(held)} 条（{_refs_text(held)}）"


def prep_hash(prep: dict) -> str:
    """Short hash of the processor's own content (PREP_KEYS), so a changed result is pushed again."""
    body = json.dumps({k: prep.get(k) for k in PREP_KEYS}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def question_key(row: dict, prep: dict) -> tuple:
    """What an open question must match to be current: the item content, the prep content, the choices and
    recommendation that work right now, and where the reproduction stands."""
    repro = row.get("repro") or {}
    state = ":".join(x for x in (repro.get("state"), repro.get("code"), repro.get("run_id")) if x) or None
    return (prep.get("basis"), prep_hash(prep), tuple(row["offer"]["choices"]), row["offer"]["recommended"], state)


def hitl_key(h: dict) -> tuple:
    """`question_key` of an open HITL item."""
    origin = h.get("origin") or {}
    return (origin.get("basis"), origin.get("prep_hash"), tuple(h.get("choices") or []), h.get("recommended"),
            origin.get("repro"))


def hitl_item_fields(row: dict, summary: str | None, questions: list | None = None) -> dict:
    """Title, body and quick replies of the HITL item for one pending decide row.

    Only decisions that work right now are offered; the body says why another one is missing. It carries the
    prep's open questions; each quick reply sends "<number or alias> <label>" (a decision, or a request for
    more detail) to the owner's chat with the bot."""
    sug, offer = row["prep"]["digest"], row["offer"]
    waits = bool(row.get("questions_open"))
    lines = ["已接受，但开工前需要你先回答下面的问题；选「接受」并写上你的回答，任务就会自动开始。" if waits
             else _suggestion_text(row)]
    if sug.get("reason"):
        lines.append(f"理由：{_one_line(sug['reason'])}")
    if summary:
        lines.append(f"摘要：{_one_line(summary)}")
    lines.extend(_repro_lines(row))
    missing = [f"{PUSH_DECISION_LABELS[d]}（{BLOCKED_LABELS[code]}）" for d, code in offer["blocked"].items()
               if code != "no_duplicate_target"]
    if missing:
        lines.append(f"现在不能选：{'、'.join(missing)}")
    if questions:
        lines.append("待你回答：")
        lines.extend(f"{i}. {_one_line(q)}" for i, q in enumerate(questions, 1))
        lines.append(f"回答问题：直接回复「{label(row)} 1. …」")
    quick = []
    for choice in offer["choices"]:
        text = PUSH_DECISION_LABELS.get(choice, choice)
        shown = text
        if choice == offer["recommended"]:
            shown = f"{text} {sug['priority']}（建议）" if sug.get("priority") else f"{text}（建议）"
        quick.append({"label": shown, "text": f"{label(row)} {text}"})
    quick.append({"label": f"💬 {FOLLOW_UP_LABEL}", "text": f"{label(row)} {FOLLOW_UP_LABEL}"})
    choice_effects = {
        "accept": {
            "label": "接受",
            "effect": "先校验预处理，再接受：建链接、按优先级入队，触发 work_item.accepted 回调。",
            "reversible": True,
            "next": "回调 + 工作项同步",
        },
        "defer": {
            "label": "推迟",
            "effect": "推迟，之后可以再决定。",
            "reversible": True,
            "next": "回调 + 工作项同步",
        },
        "decline": {
            "label": "拒绝",
            "effect": "拒绝这条工作项，关闭后无法直接通过分拣恢复。",
            "reversible": False,
            "next": "回调 work_item.declined",
        },
        "needs_info": {
            "label": "待补充",
            "effect": "转为等待提问人补充信息。",
            "reversible": True,
            "next": "回调；等待回复",
        },
        "duplicate": {
            "label": "重复",
            "effect": "标为重复，合并报告与链接到保留的条目。",
            "reversible": False,
            "next": "回调 + 工作项同步",
        },
    }
    payload = {
        "kind": "work_item_triage",
        "work_item_ref": label(row),
        "title": _one_line(row.get("title")),
        "summary": _one_line(summary) if summary else "",
        "priority": sug.get("priority") or row.get("priority") or "",
        "suggestion": sug.get("decision") or sug.get("suggestion") or "",
        "suggestion_label": PUSH_DECISION_LABELS.get(sug.get("decision") or "", ""),
        "reason": _one_line(sug["reason"]) if sug.get("reason") else "",
        "questions": [_one_line(q) for q in (questions or [])[:20]],
        "questions_open": waits,
        "duplicate_of": sug.get("duplicate_of") or sug.get("attach_to") or "",
        "blocked": dict(offer.get("blocked") or {}),
        "repos": [str(r) for r in (row.get("repos") or []) if r],
        "choice_effects": {k: v for k, v in choice_effects.items() if k in offer.get("choices", [])},
    }
    return {
        "title": f"{label(row)} {_one_line(row.get('title'))}",
        "body": "\n".join(lines),
        "quick_replies": quick,
        "payload": payload,
    }


def overview_quick_replies(rows: list[dict]) -> list[dict]:
    """One quick reply that accepts every suggestion in the overview (items whose suggestion works right now)."""
    refs = [label(r) for r in rows if r["offer"]["recommended"]]
    text = f"{ALL_SUGGESTED_LABEL}：{'、'.join(refs)}"
    # Left out when it cannot name every item (the HITL quick-reply text limit): a partial "all" would mislead.
    if not refs or len(text) > QUICK_TEXT_MAX:
        return []
    return [{"label": f"✅ {ALL_SUGGESTED_LABEL}（{len(refs)} 条）", "text": text}]


def auto_declined(item: dict) -> bool:
    return item["status"] == "declined" and item.get("reason_code") == CANNOT_REPRODUCE


def _has_nonempty_trigger(item: dict) -> bool:
    """True when `trigger` or `triggers` carries non-whitespace text."""
    t = item.get("trigger")
    if isinstance(t, str) and t.strip():
        return True
    if t and not isinstance(t, str):
        return True
    ts = item.get("triggers")
    if isinstance(ts, str) and ts.strip():
        return True
    if isinstance(ts, list):
        return any((isinstance(x, str) and bool(x.strip())) or (bool(x) and not isinstance(x, str)) for x in ts)
    return bool(ts)


def has_pre_release_gate(item: dict, pre_release_links: list[dict] | list[str] | None = None) -> bool:
    """True when `item` is itself a pre-release gate targeting an open (unreleased) work item.

    When `pre_release_links` is explicitly provided (even `[]`), it is authoritative for open targets
    so items whose `blocks_release`/`warns_release` targets are all closed/released clear automatically.
    Distinguishes source pre-release check items from target work items carrying an incoming
    `pre_release` summary dict (e.g. `{"hard_open": ..., "soft_open": ...}`).
    """
    if pre_release_links is not None:
        return bool(pre_release_links)
    modes = item.get("pre_release_modes")
    if isinstance(modes, dict) and bool(modes):
        return True
    if item.get("pre_release_mode_source"):
        return True
    if item.get("blocks_release") or item.get("warns_release"):
        return True
    return False


def is_overdue_revisit(item: dict, now_iso: str | None = None) -> bool:
    """True when a deferred/needs_info item's revisit_at timestamp has passed."""
    rev_at = item.get("revisit_at")
    if not rev_at or item.get("status") not in ("deferred", "needs_info"):
        return False
    cur = now_iso or now()
    return _iso_epoch(rev_at, float("inf")) <= _iso_epoch(cur, float("-inf"))


def gating_reasons(
    item: dict,
    blockers: list[dict] | None = None,
    pre_release_links: list[dict] | list[str] | None = None,
    *,
    now_iso: str | None = None,
) -> list[str]:
    """Return ordered list of active gating reasons keeping `item` out of immediate triage/start.

    Reasons:
    - `pre_release`: outgoing `blocks_release`/`warns_release` link to an open target (even with no text trigger)
    - `blocked`: unresolved `depends_on` blocker(s)
    - `trigger`: non-empty `trigger` or `triggers` condition
    - `revisit`: non-empty `revisit_at` still in the future (not overdue)
    """
    reasons: list[str] = []
    if has_pre_release_gate(item, pre_release_links):
        reasons.append("pre_release")
    if blockers or item.get("blocked_by"):
        reasons.append("blocked")
    if _has_nonempty_trigger(item):
        reasons.append("trigger")
    rev_at = item.get("revisit_at")
    if rev_at:
        cur = now_iso or now()
        if _iso_epoch(rev_at, float("inf")) > _iso_epoch(cur, float("-inf")):
            reasons.append("revisit")
    return reasons


def brief(item: dict) -> dict:
    base = store_model.work_item_projection(item, view="compact", include_id=True)
    out = {
        **base,
        **ident(item),
        "type": item.get("type") or item.get("kind") or DEFAULT_TYPE,
        "status": item["status"],
        "visibility": item.get("visibility") or "private",
        "bucket": item.get("bucket") or DEFAULT_BUCKET,
    }
    for key in ("parent", "project", "lane", "stage", "phase", "priority", "auto_start", "source", "ref", "title",
                "requester", "assignee", "received_at", "updated_at", "due", "revisit_at",
                "waiting_on", "trigger", "triggers", "unblock_delay", "blocked_by", "blocks_release", "warns_release",
                "blocks_completion", "derived_from", "repos", "rule_match", "released_at", "done_at",
                "result", "fixed_in", "archived_at", "archived_reason", "reason_code"):
        if item.get(key) not in (None, [], ""):
            out[key] = item[key]
    if item.get("repro"):
        out["repro"] = item["repro"]
    if item.get("repro_attempt"):
        out["repro_attempt"] = dict(item["repro_attempt"])
        if out["repro_attempt"].get("evidence"):
            out["repro_attempt"]["evidence"] = clip(out["repro_attempt"]["evidence"])
    if auto_declined(item):
        out["reopen"] = reopen_command(out)
    if item.get("prep"):
        out["prep"] = item["prep"]
        out["prep_state"] = prep_state(item)
    qs = open_questions(item)
    if qs:
        out["questions_open"] = len(qs)
    if item.get("reports"):
        out["report_count"] = len(item["reports"])
    if item.get("channel_origin"):
        out["has_channel_origin"] = True
    modes = item.get("pre_release_modes")
    if isinstance(modes, dict) and modes:
        entries = [v for v in modes.values() if isinstance(v, dict)]
        if entries:
            out["pre_release_mode_source"] = (
                "explicit" if all(v.get("source") == "explicit" for v in entries) else "auto"
            )
            out["pre_release_mode_confirmed"] = all(bool(v.get("confirmed", True)) for v in entries)
    elif item.get("pre_release_mode_source"):
        out["pre_release_mode_source"] = item["pre_release_mode_source"]
        out["pre_release_mode_confirmed"] = bool(item.get("pre_release_mode_confirmed", False))
    if (item["status"] in ("deferred", "needs_info") and item.get("revisit_at")
            and _iso_epoch(item["revisit_at"], float("inf")) <= _iso_epoch(now(), float("-inf"))):
        out["overdue"] = True
    reasons = item.get("_gating_reasons")
    if reasons is None:
        reasons = gating_reasons(item)
    out["gated"] = bool(reasons)
    if reasons:
        out["gating_reasons"] = list(reasons)
    if "_agent_auto_handled" in item:
        auto_handled = bool(item["_agent_auto_handled"])
    else:
        auto_handled = is_agent_auto_handled(item, gated=bool(reasons))
    if auto_handled or (item.get("status") == "intake" and isinstance(item.get("rule_match"), dict)):
        out["agent_auto_handled"] = auto_handled
    return out


def _sync_pre_release_summary(item: dict) -> None:
    """Derive item-level `pre_release_mode_*` summary fields from per-iteration `pre_release_modes`."""
    raw = item.get("pre_release_modes")
    modes = (
        {k: v for k, v in raw.items() if isinstance(k, str) and k and isinstance(v, dict)}
        if isinstance(raw, dict) else {}
    )
    if not modes:
        item.pop("pre_release_modes", None)
        item.pop("pre_release_mode_source", None)
        item.pop("pre_release_mode_confirmed", None)
        item.pop("pre_release_mode_reason", None)
        return
    item["pre_release_modes"] = modes
    all_confirmed = all(bool(v.get("confirmed", True)) for v in modes.values())
    all_explicit = all(v.get("source") == "explicit" for v in modes.values())
    item["pre_release_mode_confirmed"] = all_confirmed
    item["pre_release_mode_source"] = "explicit" if all_explicit else "auto"
    unconfirmed_reason = next(
        (v.get("reason") for v in modes.values() if not bool(v.get("confirmed", True)) and v.get("reason")),
        None,
    )
    if unconfirmed_reason:
        item["pre_release_mode_reason"] = unconfirmed_reason
    else:
        item.pop("pre_release_mode_reason", None)


def _ensure_pre_release_modes(item: dict, existing_pre_dsts: list[str]) -> dict[str, dict]:
    """Return a mutable per-iteration `pre_release_modes` dict, migrating legacy item-wide fields when present."""
    raw = item.get("pre_release_modes")
    if isinstance(raw, dict):
        return {k: dict(v) for k, v in raw.items() if isinstance(k, str) and k and isinstance(v, dict)}
    modes: dict[str, dict] = {}
    if item.get("pre_release_mode_source"):
        legacy_entry: dict = {
            "source": item["pre_release_mode_source"],
            "confirmed": bool(item.get("pre_release_mode_confirmed", True)),
        }
        if item.get("pre_release_mode_reason") and not legacy_entry["confirmed"]:
            legacy_entry["reason"] = item["pre_release_mode_reason"]
        for dst in existing_pre_dsts:
            modes[dst] = dict(legacy_entry)
    return modes


def _pre_release_mode_for(item: dict, iter_id: str) -> tuple[bool, str | None, str | None]:
    """Return `(confirmed, source, reason)` for a specific target iteration."""
    modes = item.get("pre_release_modes")
    if isinstance(modes, dict):
        info = modes.get(iter_id)
        if isinstance(info, dict):
            raw_conf = info.get("confirmed")
            confirmed = raw_conf if isinstance(raw_conf, bool) else True
            return confirmed, info.get("source"), info.get("reason")
        return True, None, None
    raw_conf = item.get("pre_release_mode_confirmed")
    confirmed = raw_conf if isinstance(raw_conf, bool) else True
    return confirmed, item.get("pre_release_mode_source"), item.get("pre_release_mode_reason")


def classify_pre_release_mode(*, priority: str | None = None, kind: str | None = None) -> tuple[str, str]:
    """Deterministically propose 'hard' (blocks_release) or 'soft' (warns_release) from structural fields only.

    Per D-b2af464b (harness forbids enumerating natural-language copy), free-text intent is never matched
    against hardcoded keyword sets in code; semantic overrides belong to the agent/user via the rubric
    and explicit confirmation (`--blocks-release`, `--warns-release`, `--pre-release-mode hard|soft`,
    or `intake link`).
    """
    if priority in IMMEDIATE_PRIORITIES:
        return "hard", f"priority {priority} defaults to hard release gate (blocks_release); confirm if soft reminder is intended"
    if priority in ("P2", "P3"):
        return "soft", f"priority {priority} defaults to soft release reminder (warns_release); confirm if hard release block is intended"
    if kind == "bug":
        return "hard", "bug without priority defaults to hard release gate (blocks_release); confirm if soft reminder is intended"
    kind_label = kind or "unclassified"
    return "soft", f"{kind_label} item without P0/P1 priority defaults to soft release reminder (warns_release); confirm if hard release block is intended"


def pre_release_is_open(item: dict, rec: dict, work_map: dict[str, dict]) -> bool:
    """Whether a pre-release work_item is still open (unresolved) for release gating.

    Closed: status in CLOSED_PRE_RELEASE_STATES (done, released, declined, duplicate, cancelled, archived).
    Open: intake, needs_info, ready, deferred, in_progress, verifying.
    """
    return item["status"] not in CLOSED_PRE_RELEASE_STATES


def _fetch_records(db: Data, refs: list[str]) -> dict[str, dict]:
    unique = list(dict.fromkeys(r for r in refs if r))
    if not unique:
        return {}
    recs = db.get_many(unique)
    out = {}
    for ref, rec in zip(unique, recs):
        out[ref] = rec
        if rec.get("id"):
            out[rec["id"]] = rec
    return out


def collect_pre_release_for_work_items(db: Data, wi_recs: list[dict]) -> dict[str, dict]:
    """Batch-collect pre-release work_items (hard/soft, open/closed, unconfirmed) targeting parent/epic work_items.

    Accepts work_item records with or without `links` populated; returns {work_item_id: payload}.
    """
    if not wi_recs:
        return {}
    need_links = [r["id"] for r in wi_recs if "links" not in r]
    fetched_wis = _fetch_records(db, need_links) if need_links else {}
    full_wis = [fetched_wis.get(r["id"], r) if "links" not in r else r for r in wi_recs]

    per_wi_edges: dict[str, dict[str, str]] = {}
    per_wi_completion: dict[str, list[str]] = {}
    all_src_ids: list[str] = []
    for wi in full_wis:
        if "error" in wi:
            continue
        # If both rels somehow exist on the same (src, dst), hard (blocks_release) wins.
        src_rel: dict[str, str] = {}
        comp_srcs: list[str] = []
        for edge in wi.get("links", {}).get("in", []):
            rel = edge.get("rel")
            src = edge.get("src")
            if not src:
                continue
            if rel == BLOCKS_COMPLETION_REL:
                if src not in comp_srcs:
                    comp_srcs.append(src)
                continue
            if rel not in PRE_RELEASE_RELS:
                continue
            if src not in src_rel or rel == "blocks_release":
                src_rel[src] = rel
        per_wi_edges[wi["id"]] = src_rel
        per_wi_completion[wi["id"]] = comp_srcs
        all_src_ids.extend(src_rel)
        all_src_ids.extend(comp_srcs)

    src_map = _fetch_records(db, all_src_ids)
    results: dict[str, dict] = {}
    for wi in full_wis:
        if "error" in wi:
            continue
        hard_pairs: list[tuple[tuple, dict]] = []
        soft_pairs: list[tuple[tuple, dict]] = []
        comp_pairs: list[tuple[tuple, dict]] = []
        for src_id, rel in per_wi_edges.get(wi["id"], {}).items():
            rec = src_map.get(src_id)
            if not rec or "error" in rec or rec.get("kind") != "work_item":
                continue
            item, _ = normalize(rec)
            is_open = pre_release_is_open(item, rec, {})
            confirmed, mode_source, mode_reason = _pre_release_mode_for(item, wi["id"])
            entry = {
                **ident(item),
                "title": item.get("title"),
                "type": item.get("type"),
                "status": item["status"],
                "rel": rel,
                "mode": REL_TO_MODE[rel],
                "open": is_open,
                "confirmed": confirmed,
            }
            for k in ("priority", "trigger"):
                if item.get(k) not in (None, [], ""):
                    entry[k] = item[k]
            if mode_source:
                entry["mode_source"] = mode_source
            if mode_reason:
                entry["mode_reason"] = mode_reason
            order = (0 if is_open else 1, sort_key(item))
            (hard_pairs if rel == "blocks_release" else soft_pairs).append((order, entry))
        for src_id in per_wi_completion.get(wi["id"], []):
            rec = src_map.get(src_id)
            if not rec or "error" in rec or rec.get("kind") != "work_item":
                continue
            item, _ = normalize(rec)
            is_open = item["status"] not in COMPLETION_CLOSED_STATES
            entry = {
                **ident(item),
                "title": item.get("title"),
                "type": item.get("type"),
                "status": item["status"],
                "rel": BLOCKS_COMPLETION_REL,
                "open": is_open,
            }
            for k in ("priority", "trigger"):
                if item.get(k) not in (None, [], ""):
                    entry[k] = item[k]
            comp_pairs.append(((0 if is_open else 1, sort_key(item)), entry))
        hard = [e for _, e in sorted(hard_pairs, key=lambda x: x[0])]
        soft = [e for _, e in sorted(soft_pairs, key=lambda x: x[0])]
        completion = [e for _, e in sorted(comp_pairs, key=lambda x: x[0])]
        open_hard = [e for e in hard if e["open"]]
        open_soft = [e for e in soft if e["open"]]
        open_completion = [e for e in completion if e["open"]]
        unconfirmed = [e for e in (*open_hard, *open_soft) if not e["confirmed"]]
        wi_summary = {**numbers(wi), "id": wi["id"], "alias": wi["alias"],
                      "title": (wi.get("data") or {}).get("title")}
        results[wi["id"]] = {
            "work_item": wi_summary,
            "hard": hard,
            "soft": soft,
            "open_hard": open_hard,
            "open_soft": open_soft,
            "unconfirmed": unconfirmed,
            "completion": completion,
            "open_completion": open_completion,
        }
    return results


def collect_pre_release_items(db: Data, work_item_ref: str | dict) -> dict:
    """Collect all hard (`blocks_release`) and soft (`warns_release`) work items targeting one work_item."""
    wi = work_item_ref if isinstance(work_item_ref, dict) else db.get(work_item_ref)
    if wi.get("kind") != "work_item":
        ref_name = work_item_ref if isinstance(work_item_ref, str) else label(wi)
        raise WorkItemError(f"{ref_name} is a {wi.get('kind')}, not a work_item", "usage")
    return collect_pre_release_for_work_items(db, [wi])[wi["id"]]


def ref_summary(rec: dict) -> dict:
    """Compact target/source view for relationship lists in show/next/blocked_by."""
    if "error" in rec:
        return {"id": rec.get("ref"), "status": "missing"}
    data = rec.get("data", {})
    st = data.get("status")
    if rec.get("kind") == "work_item":
        raw_st = st or data.get("state") or "intake"
        st = LEGACY_STATE.get(raw_st, raw_st)
    out = {**numbers(rec), "id": rec["id"], "alias": rec["alias"], "kind": rec["kind"]}
    if rec.get("kind") == "work_item" and data.get("type"):
        out["type"] = data["type"]
    if data.get("title"):
        out["title"] = data["title"]
    if st:
        out["status"] = st
    return out


def parse_json_arg(raw, flag: str):
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str):
        raise WorkItemError(f"{flag} must be JSON", "usage")
    text = raw.strip()
    if text.startswith("@"):
        try:
            text = Path(text[1:]).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            raise WorkItemError(f"cannot read {flag} file: {exc}", "usage")
    try:
        return json.loads(text)
    except ValueError as exc:
        raise WorkItemError(f"{flag} is not valid JSON: {exc}", "usage")


def _parse_iso_dt(value: str | None) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.timezone.utc)


def _last_activity_dt(item: dict) -> dt.datetime | None:
    candidates = [item.get("updated_at"), item.get("received_at"), item.get("created_at")]
    for entry in item.get("seen") or []:
        if isinstance(entry, dict) and entry.get("at"):
            candidates.append(entry["at"])
    parsed = [t for t in (_parse_iso_dt(c) for c in candidates) if t is not None]
    return max(parsed) if parsed else None


_UNBLOCK_DELAY_RE = re.compile(r"^([1-9][0-9]*)([mhdw])$")
_UNBLOCK_DELAY_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}
MAX_UNBLOCK_DELAY_DAYS = 3650  # 10 years upper bound prevents timedelta/datetime overflow


def parse_unblock_delay(value: str | None) -> str | None:
    """Validate structural duration for --unblock-delay (positive int + m|h|d|w, <= 3650d)."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise WorkItemError("--unblock-delay must be a positive duration such as 30m, 24h, 14d, or 2w", "usage")
    cleaned = value.strip().lower()
    match = _UNBLOCK_DELAY_RE.fullmatch(cleaned)
    if not match:
        raise WorkItemError(
            f"invalid --unblock-delay {value!r}; expected positive integer followed by m, h, d, or w (e.g. 14d)",
            "usage",
        )
    amount = int(match.group(1))
    unit = _UNBLOCK_DELAY_UNITS[match.group(2)]
    try:
        delta = dt.timedelta(**{unit: amount})
    except OverflowError as exc:
        raise WorkItemError(
            f"--unblock-delay {value!r} exceeds maximum supported duration ({MAX_UNBLOCK_DELAY_DAYS}d)",
            "usage",
        ) from exc
    if delta > dt.timedelta(days=MAX_UNBLOCK_DELAY_DAYS):
        raise WorkItemError(
            f"--unblock-delay {value!r} exceeds maximum supported duration ({MAX_UNBLOCK_DELAY_DAYS}d)",
            "usage",
        )
    return cleaned


def unblock_delay_timedelta(value: str) -> dt.timedelta:
    """Convert a validated unblock_delay string into a `datetime.timedelta`."""
    cleaned = parse_unblock_delay(value)
    match = _UNBLOCK_DELAY_RE.fullmatch(cleaned or "")
    assert match is not None
    amount = int(match.group(1))
    unit = _UNBLOCK_DELAY_UNITS[match.group(2)]
    return dt.timedelta(**{unit: amount})


def parse_trigger(value: str | None) -> str | None:
    """Validate an explicit --trigger value: None stays None, whitespace-only fails."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise WorkItemError("--trigger must be non-empty", "usage")
    return cleaned


def is_ready(
    item: dict,
    blockers: list[dict],
    pre_release_links: list[dict] | list[str] | None = None,
    *,
    now_iso: str | None = None,
) -> bool:
    if item["status"] != "ready":
        return False
    if gating_reasons(item, blockers, pre_release_links, now_iso=now_iso):
        return False
    if (item.get("type") or item.get("kind")) == "bug" and not item.get("repro"):
        return False
    if open_questions(item):
        return False
    return True


_URL_RE = re.compile(r"https?://[^\s<>()\[\]\"'，。；：！？）】》」』、]+")
_CANONICAL_RANK = {"verifying": 0, "in_progress": 0, "ready": 1, "needs_info": 2, "deferred": 2, "intake": 3}
_DASH_ENTITY_RE = re.compile(r"^/.+/-/((?:issues|work_items|merge_requests)/\d+)$")
_REPO_ENTITY_RE = re.compile(r"^/([^/]+)/([^/]+)/(issues|pull)/(\d+)$")
_WORKSPACE_VIEW_RE = re.compile(r"^/(\d+)/(?:prong/(?:stories|tasks)|bugtrace/bugs)/view/(\d+)$")
_WORKSPACE_BUG_QS_RE = re.compile(r"^/(\d+)/bugtrace/bugs/view$")
_ORG_ISSUE_RE = re.compile(r"^/organizations/[^/]+/issues/(\d+)$")
_ROOT_ISSUE_RE = re.compile(r"^/issues/(\d+)$")


def canonical_tracker_url(url: str) -> str | None:
    """Normalize a single-entity issue/PR/MR/bug tracker URL; return None for generic/doc/repo URLs."""
    if not isinstance(url, str):
        return None
    raw = url.strip().rstrip(".,;:!?)'\"]}>")
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    if scheme not in ("http", "https") or not netloc:
        return None
    path = parts.path.rstrip("/")
    if _DASH_ENTITY_RE.fullmatch(path):
        return urlunsplit((scheme, netloc, path, "", ""))
    repo_entity = _REPO_ENTITY_RE.fullmatch(path)
    if repo_entity and repo_entity.group(2) != "-":
        return urlunsplit((scheme, netloc, path, "", ""))
    if _WORKSPACE_VIEW_RE.fullmatch(path):
        return urlunsplit((scheme, netloc, path, "", ""))
    m_bug = _WORKSPACE_BUG_QS_RE.fullmatch(path)
    if m_bug or path.endswith("/bug_detail") or "/bug_detail/" in path:
        qs = parse_qs(parts.query)
        if m_bug:
            bug_id = (qs.get("bug_id") or [None])[0]
            if isinstance(bug_id, str) and bug_id.isdigit():
                return urlunsplit((scheme, netloc, f"/{m_bug.group(1)}/bugtrace/bugs/view/{bug_id}", "", ""))
        else:
            for key in ("bug_id", "id"):
                val = (qs.get(key) or [None])[0]
                if isinstance(val, str) and val.isdigit():
                    return urlunsplit((scheme, netloc, path, f"{key}={val}", ""))
    if _ORG_ISSUE_RE.fullmatch(path) or _ROOT_ISSUE_RE.fullmatch(path):
        return urlunsplit((scheme, netloc, path, "", ""))
    return None


def extract_urls(text: str) -> list[str]:
    """Extract canonical single-entity tracker URLs from free-text summary/body."""
    if not isinstance(text, str) or not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for m in _URL_RE.finditer(text):
        norm = canonical_tracker_url(m.group(0))
        if norm and norm not in seen:
            seen.add(norm)
            found.append(norm)
    return found


def _canonical_key(item: dict) -> tuple[int, float, str]:
    rank = _CANONICAL_RANK.get(item.get("status"), 9)
    ts = _iso_epoch(item.get("received_at") or item.get("created_at"), float("inf"))
    return (rank, ts, str(item.get("_id") or ""))


def find_structural_duplicate(
    item: dict,
    candidates: list[dict],
    *,
    active_linked: Callable[[dict], bool] | None = None,
) -> dict | None:
    """Find a deterministic cross-ref duplicate target for an `intake` work item.

    Matches ONLY exact canonical single-entity tracker URLs (issues, work items,
    pull/merge requests, stories, tasks, or bugs) in `links`, `ref`, or `summary`
    against another open/active work item's `links` or `ref`.
    Always keeps the more-progressed canonical item (`in_progress`/`verifying` > `ready` > earlier `received_at`).
    """
    if (item.get("status") != "intake"
            or (item.get("bucket") or DEFAULT_BUCKET) != "work"):
        return None

    item_key = _canonical_key(item)
    item_urls = {
        u for raw in [*(item.get("links") or []), item.get("ref") or "", *extract_urls(item.get("summary") or "")]
        if (u := canonical_tracker_url(raw))
    }
    if not item_urls:
        return None

    matches: list[tuple[tuple[int, float, str], dict, str]] = []
    for other in candidates:
        if other.get("_id") == item.get("_id"):
            continue
        if (other.get("bucket") or DEFAULT_BUCKET) != "work":
            continue
        status = other.get("status")
        if status not in (*OPEN_STATES, "in_progress", "verifying"):
            continue
        other_key = _canonical_key(other)
        if not (other_key < item_key):
            continue

        other_urls = {
            u for raw in [*(other.get("links") or []), other.get("ref") or ""]
            if (u := canonical_tracker_url(raw))
        }
        shared = sorted(item_urls & other_urls)
        if not shared:
            continue
        # Check `active_linked` only after a URL match so non-matching in_progress items avoid DB lookups.
        if status in ("in_progress", "verifying") and active_linked is not None and not active_linked(other):
            continue
        matches.append((other_key, other, shared[0]))

    if not matches:
        return None
    matches.sort(key=lambda m: m[0])
    _, target, matched = matches[0]
    target_ref = label(ident(target))
    reason = f"exact link match ({matched}) with {target_ref}"
    return {"target": target, "match_type": "url", "matched": matched, "reason": reason}


_HIERARCHY_NUM_RE = re.compile(r"^\d+\.\d+(?:\.\d+)*$")


def _item_numbers(item: dict) -> tuple[str | None, str | None]:
    """Return `(number, full_number)` from a normalized work item dict."""
    nums = item.get("_numbers") or {}
    num = nums.get("number") or item.get("number")
    full = nums.get("full_number") or item.get("full_number")
    return (str(num).strip() if num else None, str(full).strip() if full else None)


def _would_create_parent_cycle(child_id: str, parent_id: str, parent_map: dict[str, str]) -> bool:
    """Return True if setting `child_id.parent = parent_id` introduces a cycle."""
    if not child_id or not parent_id or child_id == parent_id:
        return True
    cur: str | None = parent_id
    seen: set[str] = {child_id}
    while cur:
        if cur in seen:
            return True
        seen.add(cur)
        cur = parent_map.get(cur)
    return False


def find_structural_parent(
    item: dict,
    candidates: list[dict],
    *,
    parent_map: dict[str, str] | None = None,
) -> dict | None:
    """Find a deterministic parent work_item using structural/identity invariants only.

    Rules (no natural-language phrase lists):
    1. Only applies when `item` has no `parent`, is not an `epic`, and is not raw `telemetry`.
    2. Candidate parents are non-telemetry `work_item`s carrying a hierarchical version number
       (`\\d+\\.\\d+(?:\\.\\d+)*`), excluding `duplicate`/`declined`/`cancelled` items and items
       belonging to a different `project` (when both sides set `project`).
    3. Respects privacy: a `shared` item is never auto-parented under a `private` item.
    4. Checks cycle-freedom via `parent_map`.
    5. Match priority:
       - `protocol_prefix`: `item`'s `full_number` starts with `<parent_number>/`.
       - `number_ref`: `item`'s `title` (or `summary`, only if `title` has no match) contains
         an exact parent-number token bounded by non-version/non-alphanumeric characters
         (excluding multi-version `+` combinations and `<num>/D-...` decision references).
         If more than one distinct candidate parent matches in the same field, returns `None`
         rather than guessing.
    """
    if item.get("parent"):
        return None
    if (item.get("type") or item.get("kind")) == "epic":
        return None
    if (item.get("bucket") or DEFAULT_BUCKET) == "telemetry":
        return None

    item_id = item.get("_id") or item.get("id")
    if not item_id:
        return None
    item_vis = item.get("visibility") or "private"
    item_proj = item.get("project")

    eff_parent_map: dict[str, str] = {}
    if parent_map is not None:
        eff_parent_map.update(parent_map)
    else:
        for c in candidates:
            cid = c.get("_id") or c.get("id")
            cp = c.get("parent")
            if cid and cp:
                eff_parent_map[cid] = cp

    # Collect eligible numbered parents keyed by their exact `number`.
    parents_by_num: dict[str, dict] = {}
    for c in candidates:
        cid = c.get("_id") or c.get("id")
        if not cid or cid == item_id:
            continue
        if (c.get("bucket") or DEFAULT_BUCKET) == "telemetry":
            continue
        if c.get("status") in ("duplicate", "declined", "cancelled"):
            continue
        c_proj = c.get("project")
        if item_proj and c_proj and item_proj != c_proj:
            continue
        c_vis = c.get("visibility") or "private"
        if item_vis == "shared" and c_vis != "shared":
            continue
        c_num, _ = _item_numbers(c)
        if not c_num or not _HIERARCHY_NUM_RE.match(c_num):
            continue
        if _would_create_parent_cycle(item_id, cid, eff_parent_map):
            continue
        # Prefer epic if two records somehow share the same number string.
        prev = parents_by_num.get(c_num)
        if prev is None or (prev.get("type") != "epic" and c.get("type") == "epic"):
            parents_by_num[c_num] = c

    if not parents_by_num:
        return None

    _, item_full = _item_numbers(item)
    if item_full and "/" in item_full:
        prefix = item_full.split("/", 1)[0].strip()
        target = parents_by_num.get(prefix)
        if target is not None:
            t_ref = label(ident(target))
            return {
                "target": target,
                "match_type": "protocol_prefix",
                "matched": prefix,
                "reason": f"full_number prefix {prefix}/ matches parent {t_ref}",
            }

    # Check exact parent-number token in title, then summary (only if unambiguous).
    for field_name in ("title", "summary"):
        text = str(item.get(field_name) or "")
        if not text:
            continue
        hits: dict[str, dict] = {}
        for num, target in parents_by_num.items():
            esc = re.escape(num)
            # Match bounded version/id token; skip `<num>/D-<id>` decision refs and `+<num>`/`<num>+` combos.
            pat = re.compile(rf"(?<![\w.+]){esc}(?![\w.+]|/D-[\w-]+)")
            if pat.search(text):
                hits[target.get("_id") or target.get("id")] = target
        if len(hits) == 1:
            target = next(iter(hits.values()))
            matched_num, _ = _item_numbers(target)
            t_ref = label(ident(target))
            return {
                "target": target,
                "match_type": "number_ref",
                "matched": matched_num,
                "reason": f"{field_name} references parent {t_ref} ({matched_num})",
            }
        if len(hits) > 1:
            # Ambiguous multi-parent mention in this field; do not guess.
            return None
    return None


def sort_key(item: dict):
    # Same priority: earlier due first (items without due last), then earlier received.
    return (
        item.get("priority") or "P9",
        _iso_epoch(item.get("due"), float("inf")),
        _iso_epoch(item.get("received_at"), float("-inf")),
    )


class WorkItems:
    def __init__(self, data: Data, project: str | None, rules: dict | None,
                 delivery_cfg: dict | None = None, state_root: Path | None = None):
        self.data, self.project, self.rules = data, project, rules
        self.delivery_cfg = delivery_cfg if isinstance(delivery_cfg, dict) else None
        self.state_root = Path(state_root) if state_root is not None else None
        self.notes: list[str] = []  # warnings for the caller to show next to the result
        self.held: list[dict] = []  # bugs the last decide view left out until the autopilot has reproduced them

    def _state_root(self) -> Path | None:
        if self.state_root is not None:
            return self.state_root
        try:
            import config as cfg_mod  # noqa: PLC0415
            return cfg_mod.state_root()
        except (ImportError, OSError, ValueError):
            return None
        except Exception as exc:
            if exc.__class__.__name__ != "LoomeError":
                raise
            return None

    @staticmethod
    def _validate_attachments_input(raw_attachments: list[Any]) -> tuple[list[Path], list[dict]]:
        local_paths: list[Path] = []
        dict_entries: list[dict] = []
        for entry in raw_attachments:
            if isinstance(entry, dict):
                cleaned = {k: v for k, v in entry.items() if k not in ("local_path", "preview_path")}
                try:
                    dict_entries.append(media_mod.normalize_attachment_entry(cleaned))
                except media_mod.MediaError as exc:
                    raise WorkItemError(str(exc), exc.code) from exc
            elif isinstance(entry, (str, Path)):
                try:
                    local_paths.append(media_mod.validate_local_attachment(entry))
                except media_mod.MediaError as exc:
                    raise WorkItemError(str(exc), exc.code) from exc
            else:
                raise WorkItemError("attachment must be a file path or attachment object", "usage")
        return local_paths, dict_entries

    def _ingest_attachments(
        self,
        item_ref: str,
        local_paths: list[Path],
        dict_entries: list[dict],
        *,
        origin: str = "local",
    ) -> list[dict]:
        ingested: list[dict] = []
        if local_paths:
            sr = self._state_root()
            if sr is None:
                raise WorkItemError("cannot store local attachments without state_root", "usage")
            try:
                ingested = media_mod.ingest_local_attachments(sr, item_ref, local_paths, origin=origin)
            except media_mod.MediaError as exc:
                raise WorkItemError(str(exc), exc.code) from exc
        return media_mod.merge_attachments(dict_entries, ingested)

    def _merge_duplicate_add_attachments(
        self,
        item_id: str,
        item_alias: str | None,
        local_att_paths: list[Path],
        dict_att_entries: list[dict],
    ) -> None:
        if not (local_att_paths or dict_att_entries):
            return
        merged_atts = self._ingest_attachments(
            item_alias or item_id, local_att_paths, dict_att_entries, origin="local",
        )
        if not merged_atts:
            return

        def _merge_att_fn(cur):
            updated = media_mod.merge_attachments(cur.get("attachments") or [], merged_atts)
            if updated == (cur.get("attachments") or []):
                return {"_unchanged": True}
            cur["attachments"] = updated
            cur["updated_at"] = now()
            return {"attachments": updated}

        self.mutate(item_id, _merge_att_fn)

    # -- sidecar helpers
    def _feedback_map(self) -> dict[str, dict]:
        """Batch-load all linked private feedback sidecars keyed by target `work_item` ID."""
        try:
            fb_recs = self.data.q(kind="feedback", limit=0)
        except DataError as exc:
            if exc.code == "uninitialized":
                return {}
            raise
        out: dict[str, dict] = {}
        missing_wi_ids: list[str] = []
        for fb in fb_recs:
            fb_data = fb.get("data") or {}
            wi_id = fb_data.get("wi_id") or fb_data.get("target_work_item")
            if isinstance(wi_id, str) and wi_id:
                if wi_id not in out:
                    out[wi_id] = fb_data
            elif isinstance(fb.get("id"), str):
                missing_wi_ids.append(fb["id"])
        if missing_wi_ids:
            for full_fb in self.data.get_many(missing_wi_ids):
                if not isinstance(full_fb, dict) or "error" in full_fb:
                    continue
                fb_data = full_fb.get("data") or {}
                for edge in (full_fb.get("links") or {}).get("out", []):
                    if edge.get("rel") == "sources" and isinstance(edge.get("dst"), str) and edge["dst"].startswith("wi-"):
                        if edge["dst"] not in out:
                            out[edge["dst"]] = fb_data
        return out

    def _visible_projects(self) -> set[str] | None:
        """Projects visible to this queue: current project, shared `loome` harness, and any configured extras."""
        if not self.project:
            return None
        if self.project == store_model.PERSONAL_SPACE:
            return {self.project}
        allowed: set[str] = {self.project, "loome"}
        if isinstance(self.delivery_cfg, dict):
            for key in ("projects", "harness_projects"):
                extra = self.delivery_cfg.get(key)
                if isinstance(extra, list):
                    for proj in extra:
                        if isinstance(proj, str) and proj.strip():
                            allowed.add(proj.strip())
        return allowed

    def _in_own_project(self, item: dict) -> bool:
        """True when `item` belongs to this queue's own project (never cross-project `loome`/extra items)."""
        return not self.project or store_model.matches_project(item, self.project, allow_unscoped=True)

    def own_project_items(self) -> list[dict]:
        """Return only work items belonging to this queue's own project (excluding cross-project harness items)."""
        return [i for i in self.all() if self._in_own_project(i)]

    # -- reads
    def all(self) -> list[dict]:
        try:
            recs = self.data.q(kind="work_item", limit=0)
        except DataError as exc:
            if exc.code == "uninitialized":
                return []
            raise
        fb_map = self._feedback_map()
        items = [normalize(r, fb_map.get(r["id"]))[0] for r in recs]
        visible = self._visible_projects()
        if visible is not None:
            items = [
                i for i in items
                if any(
                    store_model.matches_project(i, proj, allow_unscoped=(proj == self.project))
                    for proj in visible
                )
            ]
        return items

    def load(self, ref: str) -> tuple[dict, int]:
        rec = self.data.get(ref)
        if rec["kind"] != "work_item":
            raise WorkItemError(f"{ref} is a {rec['kind']}, not a work_item")
        fb = load_feedback_for(self.data, rec)
        fb_data = fb.get("data") if isinstance(fb, dict) else None
        item, rev = normalize(rec, fb_data)
        if fb is not None:
            item["_fb_id"] = fb["id"]
        return item, rev

    def save(self, item: dict, rev: int) -> None:
        clean_wi = stored(item)
        self.data.update(item["_id"], clean_wi, expect_rev=rev, replace=True)
        new_snap = _sidecar_snapshot(item)
        old_snap = item.get("_fb_orig", "{}")
        if new_snap != old_snap:
            sidecar_patch = {k: (item[k] if k in item else None) for k in PRIVATE_ONLY_FIELDS}
            # Preserve None removals while dropping empty default lists unless already stored.
            for list_key in ("reports", "callbacks", "attachments"):
                if sidecar_patch.get(list_key) == []:
                    sidecar_patch[list_key] = None
            has_any = any(v is not None for v in sidecar_patch.values())
            if has_any or item.get("_fb_id"):
                update_feedback(self.data, item["_id"], item.get("title") or item["_id"], sidecar_patch)
            item["_fb_orig"] = new_snap

    def mutate(self, ref: str, fn):
        """Read, change and write with --expect-rev; retry when someone wrote in between."""
        for attempt in range(RETRIES):
            item, rev = self.load(ref)
            result = fn(item)
            if result is None or result.pop("_unchanged", False):
                return result
            try:
                self.save(item, rev)
                return result
            except DataError as exc:
                if exc.exit_code != 3 or attempt == RETRIES - 1:
                    raise
                time.sleep(random.uniform(0.02, 0.1) * (attempt + 1))
        return None

    # -- relationships & readiness
    def _validate_target(self, rel: str, ref: str, src_id: str | None = None, *,
                         label_name: str | None = None) -> dict:
        if rel not in LINK_TARGETS:
            raise WorkItemError(f"unknown link relation {rel!r}; use: {', '.join(LINK_RELS)}", "usage")
        shown = label_name or rel
        target = self.data.get(ref)
        if src_id and target["id"] == src_id:
            raise WorkItemError(f"a work_item cannot {shown} itself", "usage")
        if target["kind"] not in LINK_TARGETS[rel]:
            allowed = ", ".join(LINK_TARGETS[rel])
            raise WorkItemError(f"{shown} target {ref!r} is a {target['kind']}; allowed: {allowed}", "usage")
        return target

    @staticmethod
    def _check_no_release_self_deadlock(item: dict, rec: dict, target: dict) -> None:
        """Reject linking `blocks_release` onto a work_item this item already IS or has as self."""
        if target["id"] == item["_id"]:
            raise WorkItemError(
                f"self-deadlock: {label(ident(item))} cannot blocks_release itself",
                "invalid",
            )

    def _has_dep_path(self, start_id: str, goal_id: str) -> bool:
        """True if `start_id` already reaches `goal_id` along outgoing `depends_on` edges."""
        seen, frontier = set(), [start_id]
        while frontier:
            cur = frontier.pop()
            if cur == goal_id:
                return True
            if cur in seen:
                continue
            seen.add(cur)
            try:
                rec = self.data.get(cur)
            except DataError as exc:
                if exc.code == "not_found":
                    continue
                raise
            if rec.get("kind") != "work_item":
                continue
            for edge in rec.get("links", {}).get("out", []):
                if edge["rel"] == "depends_on" and edge["dst"] not in seen:
                    frontier.append(edge["dst"])
        return False

    def _fetch_map(self, refs: list[str]) -> dict[str, dict]:
        unique = list(dict.fromkeys(r for r in refs if r))
        if not unique:
            return {}
        recs = self.data.get_many(unique)
        out = {}
        for ref, rec in zip(unique, recs):
            out[ref] = rec
            if rec.get("id"):
                out[rec["id"]] = rec
        return out

    def _blocker_for(self, dst_id: str, targets: dict[str, dict], _unused: dict[str, dict] | None = None) -> dict | None:
        rec = targets.get(dst_id)
        if not rec or "error" in rec:
            return {"id": dst_id, "status": "missing"}
        kind = rec["kind"]
        summary = ref_summary(rec)
        if kind == "work_item":
            st = rec.get("data", {}).get("status") or "intake"
            st = LEGACY_STATE.get(st, st)
            return None if st in RESOLVED_WORK_STATES else {**summary, "status": st}
        return {**summary, "status": "unresolved"}

    def _blockers_from(self, rec_map: dict[str, dict], items: list[dict],
                       targets: dict[str, dict]) -> dict[str, list[dict]]:
        """Resolve `depends_on` targets in `targets` into per-item `blocked_by` lists."""
        blockers: dict[str, list[dict]] = {}
        for item in items:
            rec = rec_map.get(item["_id"], {})
            out_deps = [e["dst"] for e in rec.get("links", {}).get("out", []) if e["rel"] == "depends_on"]
            unresolved = []
            for dst_id in out_deps:
                b = self._blocker_for(dst_id, targets)
                if b is not None:
                    unresolved.append(b)
            blockers[item["_id"]] = unresolved
        return blockers

    def _is_open_pre_release_target(self, rec: dict | None) -> bool:
        """True when a `blocks_release`/`warns_release` target work_item is still open (not closed/released)."""
        if not rec or "error" in rec:
            return False
        if rec.get("kind") != "work_item":
            return True
        st = (rec.get("data") or {}).get("status") or "intake"
        st = LEGACY_STATE.get(st, st)
        return st not in CLOSED_PRE_RELEASE_STATES

    def _pre_release_links_from(self, rec_map: dict[str, dict], items: list[dict]) -> dict[str, dict[str, list[str]]]:
        """Extract active outgoing `blocks_release` and `warns_release` open target IDs per item from `rec_map`."""
        dst_ids = list(dict.fromkeys(
            e["dst"]
            for item in items
            for e in rec_map.get(item["_id"], {}).get("links", {}).get("out", [])
            if e.get("rel") in PRE_RELEASE_RELS and e.get("dst")
        ))
        targets = self._fetch_map(dst_ids) if dst_ids else {}
        out: dict[str, dict[str, list[str]]] = {}
        for item in items:
            rec = rec_map.get(item["_id"], {})
            blocks, warns = [], []
            for e in rec.get("links", {}).get("out", []):
                rel = e.get("rel")
                dst = e.get("dst")
                if not dst or rel not in PRE_RELEASE_RELS:
                    continue
                if not self._is_open_pre_release_target(targets.get(dst)):
                    continue
                if rel == "blocks_release" and dst not in blocks:
                    blocks.append(dst)
                elif rel == "warns_release" and dst not in warns:
                    warns.append(dst)
            if blocks or warns:
                out[item["_id"]] = {"blocks_release": blocks, "warns_release": warns}
        return out

    def _enrich_links(self, items: list[dict]) -> tuple[dict[str, dict], dict[str, list[dict]]]:
        """Batch-load link graphs and compute unresolved `blocked_by` lists for `items`."""
        if not items:
            return {}, {}
        rec_map = self._fetch_map([i["_id"] for i in items])
        dep_ids = [
            e["dst"]
            for rec in rec_map.values()
            if "error" not in rec
            for e in rec.get("links", {}).get("out", [])
            if e["rel"] == "depends_on"
        ]
        targets = self._fetch_map(dep_ids)
        return rec_map, self._blockers_from(rec_map, items, targets)

    # -- commands
    def add(self, a, *, skip_rules: bool = False) -> dict:
        norm_source = store_model.normalize_source(a.source) or a.source
        if norm_source not in sources():
            raise WorkItemError(f"unknown source {a.source!r}; known: {', '.join(sources())}", "usage")
        raw_bucket = getattr(a, "bucket", None)
        if raw_bucket is not None and raw_bucket not in BUCKETS:
            raise WorkItemError(f"unknown bucket {raw_bucket!r}; expected: {', '.join(BUCKETS)}", "usage")
        bucket = raw_bucket or ("telemetry" if norm_source == "telemetry" else DEFAULT_BUCKET)
        raw_wtype = getattr(a, "type", None) or getattr(a, "kind", None)
        wtype = raw_wtype or ("improvement" if bucket == "suggestion" else DEFAULT_TYPE)
        if wtype not in TYPES:
            raise WorkItemError(f"unknown type {wtype!r}; expected: {', '.join(TYPES)}", "usage")
        raw_visibility = getattr(a, "visibility", None)
        if raw_visibility is not None and raw_visibility not in VISIBILITIES:
            raise WorkItemError(f"unknown visibility {raw_visibility!r}; expected: {', '.join(VISIBILITIES)}", "usage")
        if bucket == "suggestion":
            if raw_visibility == "shared":
                raise WorkItemError("suggestion items must have visibility 'private' until accepted into work", "usage")
            if getattr(a, "auto_start", False):
                raise WorkItemError("suggestion items cannot enable auto_start", "usage")
        raw_parent = getattr(a, "parent", None)
        raw_origin = parse_json_arg(getattr(a, "channel_origin", None), "--channel-origin")
        try:
            channel_origin = inputs_mod.validate_channel_origin(raw_origin) if raw_origin is not None else None
        except inputs_mod.InputLedgerError as exc:
            raise WorkItemError(str(exc), "usage") from exc
        raw_cbs = getattr(a, "callback", None) or []
        callbacks_list: list[dict] = []
        for raw_cb in raw_cbs:
            parsed_cb = parse_json_arg(raw_cb, "--callback")
            try:
                callbacks_list.append(callbacks_mod.validate_callback(parsed_cb))
            except callbacks_mod.CallbackError as exc:
                raise WorkItemError(str(exc), "usage") from exc
        input_id = getattr(a, "input_id", None)
        if input_id is not None and (not isinstance(input_id, str) or not input_id.strip()):
            raise WorkItemError("--input-id must be non-empty", "usage")
        input_id = input_id.strip() if isinstance(input_id, str) else None
        raw_attachments = list(getattr(a, "attachment", None) or getattr(a, "attachments", None) or [])
        local_att_paths, dict_att_entries = self._validate_attachments_input(raw_attachments)
        if local_att_paths and self._state_root() is None:
            raise WorkItemError("cannot store local attachments without state_root", "usage")

        received = iso_time(a.received_at, "--received-at") if a.received_at else None
        due = iso_time(a.due, "--due", end_of_day=True) if a.due else None
        trigger = parse_trigger(getattr(a, "trigger", None))
        unblock_delay = parse_unblock_delay(getattr(a, "unblock_delay", None))
        subject_version = getattr(a, "subject_version", None)
        raw_blocks = getattr(a, "blocks_release", None) or []
        raw_warns = getattr(a, "warns_release", None) or []
        raw_blocks_completion = getattr(a, "blocks_completion", None) or []
        raw_pre = getattr(a, "pre_release", None) or []
        raw_pre_mode = getattr(a, "pre_release_mode", None)
        if raw_pre_mode is not None and not raw_pre:
            raise WorkItemError("--pre-release-mode requires --pre-release", "usage")
        pre_mode = raw_pre_mode or "auto"
        if pre_mode not in PRE_RELEASE_MODES:
            raise WorkItemError(f"unknown --pre-release-mode {pre_mode!r}; expected: {', '.join(PRE_RELEASE_MODES)}",
                                "usage")
        self.data.ensure()
        parent_id: str | None = None
        if raw_parent:
            p_rec = self.data.get(raw_parent)
            if p_rec["kind"] != "work_item":
                raise WorkItemError(f"--parent {raw_parent!r} is a {p_rec['kind']}, not a work_item", "usage")
            parent_id = p_rec["id"]
        derived_targets = list({
            t["id"]: t for r in (getattr(a, "derived_from", None) or [])
            for t in (self._validate_target("derived_from", r),)
        }.values())
        dep_targets = list({
            t["id"]: t for r in (getattr(a, "depends_on", None) or [])
            for t in (self._validate_target("depends_on", r),)
        }.values())
        hard_map = {
            t["id"]: t for r in raw_blocks
            for t in (self._validate_target("blocks_release", r),)
        }
        soft_map = {
            t["id"]: t for r in raw_warns
            for t in (self._validate_target("warns_release", r),)
        }
        completion_targets = list({
            t["id"]: t for r in raw_blocks_completion
            for t in (self._validate_target(BLOCKS_COMPLETION_REL, r),)
        }.values())
        overlap = sorted(set(hard_map) & set(soft_map))
        if overlap:
            names = ", ".join(label(hard_map[i]) for i in overlap)
            raise WorkItemError(f"cannot pass the same work_item to both --blocks-release and --warns-release: {names}",
                                "usage")
        pre_validate_rel = MODE_TO_REL.get(pre_mode, "blocks_release")
        pre_validate_label = MODE_TO_REL.get(pre_mode, "pre_release")
        pre_map = {
            t["id"]: t for r in raw_pre
            for t in (self._validate_target(pre_validate_rel, r, label_name=pre_validate_label),)
        }
        ts = received or now()
        initial_status = getattr(a, "status", None) or "intake"
        if initial_status not in STATES:
            raise WorkItemError(f"unknown status {initial_status!r}; expected: {', '.join(STATES)}", "usage")
        if bucket == "suggestion" and initial_status not in ("intake", "needs_info", "deferred"):
            raise WorkItemError(
                f"suggestion items cannot start in status {initial_status!r}; allowed: intake, needs_info, deferred",
                "usage",
            )
        # Default to private on intake creation so rule auto-accept does not silently promote to shared.
        # Personal Space items are always private (synced only to loome-env).
        is_personal = self.project == store_model.PERSONAL_SPACE
        if is_personal and raw_visibility == "shared":
            raise WorkItemError("personal space work_item must have visibility='private'", "usage")
        visibility = "private" if (is_personal or bucket == "suggestion") else (raw_visibility or "private")
        priority = a.priority or ("P3" if bucket == "suggestion" else None)
        aliases = load_actor_aliases(self.rules)
        norm_source = store_model.normalize_source(a.source) or a.source
        raw_owner = (self.rules or {}).get("owner")
        owner = store_model.normalize_actor(raw_owner, aliases)
        raw_req = store_model.normalize_actor(a.requester, aliases)
        norm_assignee = store_model.normalize_actor(a.assignee, aliases)
        norm_by = store_model.normalize_actor(a.by, aliases) or a.by
        eff_requester = raw_req
        if (not eff_requester and norm_source == "manual" and owner
                and not _has_external_origin(channel_origin)
                and norm_by == owner):
            eff_requester = owner
        item = {
            "title": a.title, "summary": a.summary or "", "project": self.project, "source": norm_source,
            "bucket": bucket, "ref": a.ref, "requester": eff_requester, "assignee": norm_assignee,
            "type": wtype, "repos": a.repo or [], "priority": priority, "links": a.link or [],
            "received_at": ts, "created_at": ts, "due": due, "trigger": trigger,
            **({"unblock_delay": unblock_delay} if unblock_delay else {}),
            "updated_at": ts, "status": initial_status, "visibility": visibility,
            "auto_start": False,
            "history": [{"at": ts, "by": norm_by, "state": initial_status}],
        }
        if parent_id:
            item["parent"] = parent_id
        if channel_origin is not None:
            item["channel_origin"] = channel_origin
        if callbacks_list:
            item["callbacks"] = callbacks_list
        if input_id is not None:
            item["input_ids"] = [input_id]
        if isinstance(subject_version, str) and subject_version.strip():
            sv = subject_version.strip()
            item["subject_version"] = sv
            item["seen_versions"] = [sv]
        # Auto-attach source adapter default callbacks onto the private sidecar payload.
        explicit_cb_ids = {c["id"] for c in callbacks_list}
        for acb in callbacks_mod.adapter_default_callbacks(item, delivery_cfg=self.delivery_cfg):
            if acb["id"] not in explicit_cb_ids:
                callbacks_list.append(acb)
                explicit_cb_ids.add(acb["id"])
        if callbacks_list:
            item["callbacks"] = callbacks_list
        if dict_att_entries:
            item["attachments"] = media_mod.merge_attachments([], dict_att_entries)
        matched = None if skip_rules else apply_rules(item, self.rules, at=received)
        if bucket == "suggestion":
            item["auto_start"] = False
        auto_mode: str | None = None
        auto_rel: str | None = None
        auto_reason: str | None = None
        auto_targets: list[dict] = []
        if pre_map:
            if pre_mode == "auto":
                auto_mode, auto_reason = classify_pre_release_mode(priority=item.get("priority"), kind=item.get("type"))
                auto_rel = MODE_TO_REL[auto_mode]
                target_map = hard_map if auto_rel == "blocks_release" else soft_map
                other_map = soft_map if auto_rel == "blocks_release" else hard_map
                for tid, target in pre_map.items():
                    if tid in other_map:
                        raise WorkItemError(
                            f"work_item {label(target)} conflicts between explicit pre-release flag and auto mode ({auto_rel})",
                            "usage",
                        )
                    if tid not in target_map:
                        target_map[tid] = target
                        auto_targets.append(target)
            else:
                chosen_rel = MODE_TO_REL[pre_mode]
                target_map = hard_map if chosen_rel == "blocks_release" else soft_map
                other_map = soft_map if chosen_rel == "blocks_release" else hard_map
                for tid, target in pre_map.items():
                    if tid in other_map:
                        raise WorkItemError(
                            f"work_item {label(target)} cannot be linked as both blocks_release and warns_release",
                            "usage",
                        )
                    target_map[tid] = target
        for existing in self.all():
            if (
                self._in_own_project(existing)
                and existing.get("source") == norm_source
                and existing.get("ref") == a.ref
            ):
                seen_res = self._seen(existing["_id"], a.summary, subject_version=subject_version,
                                      event_at=received, by=a.by)
                if raw_attachments:
                    self._merge_duplicate_add_attachments(
                        existing["_id"], existing.get("_alias"), local_att_paths, dict_att_entries,
                    )
                return seen_res
        hard_targets = list(hard_map.values())
        soft_targets = list(soft_map.values())
        auto_ids = {t["id"] for t in auto_targets}
        pre_release_modes: dict[str, dict] = {}
        for tid in (*hard_map, *soft_map):
            if tid in auto_ids:
                pre_release_modes[tid] = {"source": "auto", "confirmed": False, "reason": auto_reason}
            else:
                pre_release_modes[tid] = {"source": "explicit", "confirmed": True}
        if pre_release_modes:
            item["pre_release_modes"] = pre_release_modes
            _sync_pre_release_summary(item)
        # Split private-only fields BEFORE creating the work_item so it can promote to shared in place.
        clean_raw, sidecar_data = split_private_fields({k: v for k, v in item.items() if v is not None})
        det_key = json.dumps([self.project or "", norm_source, a.ref], ensure_ascii=False, separators=(",", ":"))
        op = "wi-add-" + hashlib.sha256(det_key.encode("utf-8")).hexdigest()[:32]
        try:
            out = self.data.add("work_item", clean_raw, op_id=op, key=det_key)
        except DataError as exc:
            if exc.code != "conflict":
                raise
            found = [
                i for i in self.all()
                if self._in_own_project(i)
                and i.get("source") == norm_source
                and i.get("ref") == a.ref
            ]
            if not found:
                raise
            seen_res = self._seen(found[0]["_id"], a.summary, subject_version=subject_version,
                                  event_at=received, by=a.by)
            if raw_attachments:
                self._merge_duplicate_add_attachments(
                    found[0]["_id"], found[0].get("_alias"), local_att_paths, dict_att_entries,
                )
            return seen_res
        rec = out["record"]
        if out.get("replayed"):
            seen_res = self._seen(rec["id"], a.summary, subject_version=subject_version,
                                  event_at=received, by=a.by)
            if raw_attachments:
                self._merge_duplicate_add_attachments(
                    rec["id"], rec.get("alias"), local_att_paths, dict_att_entries,
                )
            return seen_res
        if local_att_paths:
            ingested_atts = self._ingest_attachments(
                rec.get("alias") or rec["id"], local_att_paths, dict_att_entries, origin="local",
            )
            if ingested_atts:
                sidecar_data["attachments"] = ingested_atts
        if sidecar_data:
            get_or_create_feedback(self.data, rec["id"], a.title, initial={
                **sidecar_data,
                **({"source": norm_source} if norm_source else {}),
                **({"requester": eff_requester} if eff_requester else {}),
                **({"project": self.project} if self.project else {}),
            })
        for t in derived_targets:
            self.data.link(rec["id"], "derived_from", t["id"])
        for t in dep_targets:
            self.data.link(rec["id"], "depends_on", t["id"])
        for t in hard_targets:
            self.data.link(rec["id"], "blocks_release", t["id"])
        for t in soft_targets:
            self.data.link(rec["id"], "warns_release", t["id"])
        for t in completion_targets:
            self.data.link(rec["id"], BLOCKS_COMPLETION_REL, t["id"])
        res = {**numbers(rec), "id": rec["id"], "alias": rec["alias"],
               "type": rec["data"].get("type", wtype),
               "visibility": rec["data"].get("visibility", visibility),
               "status": rec["data"]["status"], "bucket": rec["data"].get("bucket", bucket), "rule": matched,
               **({"parent": parent_id} if parent_id else {}),
               **({"unblock_delay": unblock_delay} if unblock_delay else {}),
               **({"rule_match": sidecar_data["rule_match"]} if sidecar_data.get("rule_match") else {})}
        if derived_targets:
            res["derived_from"] = [ref_summary(t) for t in derived_targets]
        if dep_targets:
            res["depends_on"] = [ref_summary(t) for t in dep_targets]
        if hard_targets:
            res["blocks_release"] = [ref_summary(t) for t in hard_targets]
        if soft_targets:
            res["warns_release"] = [ref_summary(t) for t in soft_targets]
        if completion_targets:
            res["blocks_completion"] = [ref_summary(t) for t in completion_targets]
        if auto_targets and auto_mode and auto_rel:
            other_rel = "warns_release" if auto_rel == "blocks_release" else "blocks_release"
            other_mode = REL_TO_MODE[other_rel]
            target_placeholder = label(auto_targets[0]) if len(auto_targets) == 1 else "<work_item>"
            item_ref = label(res)
            res["pre_release_confirm"] = {
                "mode": auto_mode,
                "rel": auto_rel,
                "targets": [ref_summary(t) for t in auto_targets],
                "reason": auto_reason,
                "needs_confirmation": True,
                "how_to_confirm": f"delivery.py work-item link {item_ref} {auto_rel} {target_placeholder}",
                "how_to_switch": f"delivery.py work-item link {item_ref} {other_rel} {target_placeholder}",
            }
            self.notes.append(
                f"{item_ref} linked as {auto_mode} ({auto_rel}) by auto mode ({auto_reason}); "
                f"confirm with the user whether hard (blocks_release) or soft (warns_release) is intended: "
                f"confirm via `delivery.py work-item link {item_ref} {auto_rel} {target_placeholder}` or switch to {other_mode} "
                f"via `delivery.py work-item link {item_ref} {other_rel} {target_placeholder}`"
            )
        elif trigger and not hard_targets and not soft_targets:
            suggested_mode, reason = classify_pre_release_mode(priority=item.get("priority"), kind=item.get("type"))
            suggested_rel = MODE_TO_REL[suggested_mode]
            item_ref = label(res)
            res["pre_release_hint"] = {
                "suggested_mode": suggested_mode,
                "suggested_rel": suggested_rel,
                "reason": reason,
                "trigger": trigger,
                "how_to_link": f"delivery.py work-item link {item_ref} {suggested_rel} <work_item>",
            }
            self.notes.append(
                f"{item_ref} has --trigger {trigger!r} without a pre-release work_item link; "
                f"if this is a pre-release check, confirm hard (blocks_release) vs soft (warns_release) "
                f"(structural default: {suggested_mode}; {reason}) and run "
                f"`delivery.py work-item link {item_ref} blocks_release|warns_release <work_item>`"
            )
        return res

    def _linked_work_done(self, item: dict) -> bool:
        """True when a work item has child work items and all of them are closed."""
        try:
            children = self.data.q(kind="work_item", parent=item["_id"])
        except DataError:
            return False
        if not children:
            return False
        for rec in children:
            if rec["data"].get("status") not in ("done", "released", "cancelled", "archived"):
                return False
        return True

    @staticmethod
    def _semver_tuple(ver: str) -> tuple[int, ...] | None:
        m = re.fullmatch(r"v?(\d+(?:\.\d+)*)", ver.strip(), re.I)
        if not m:
            return None
        return tuple(int(part) for part in m.group(1).split("."))

    @classmethod
    def _is_newer_version(cls, incoming: str, fixed_in: str, prior_versions: set[str]) -> bool:
        inc, fix = incoming.strip(), fixed_in.strip()
        if not inc or not fix or inc == fix:
            return False
        t_inc, t_fix = cls._semver_tuple(inc), cls._semver_tuple(fix)
        if t_inc is not None and t_fix is not None:
            # Pad shorter tuple with zeros so v1.0 < v1.0.1 and v1.0 == v1.0.0.
            n = max(len(t_inc), len(t_fix))
            return t_inc + (0,) * (n - len(t_inc)) > t_fix + (0,) * (n - len(t_fix))
        # Opaque version (commit hash / fingerprint): reject versions already seen before fixed_in.
        return inc not in prior_versions

    @staticmethod
    def _is_older_time(event_at: str | None, fixed_at: str | None) -> bool:
        if not event_at or not fixed_at:
            return False
        try:
            e_dt = dt.datetime.fromisoformat(event_at.replace("Z", "+00:00"))
            f_dt = dt.datetime.fromisoformat(fixed_at.replace("Z", "+00:00"))
        except ValueError:
            return False
        if e_dt.tzinfo is None:
            e_dt = e_dt.replace(tzinfo=dt.timezone.utc)
        if f_dt.tzinfo is None:
            f_dt = f_dt.replace(tzinfo=dt.timezone.utc)
        return e_dt <= f_dt

    def _seen(self, item_id: str, note: str | None, *, subject_version: str | None = None,
              event_at: str | None = None, by: str = "agent") -> dict:
        def fn(item):
            ts = now()
            sv = subject_version.strip() if isinstance(subject_version, str) and subject_version.strip() else None
            entry = {"at": ts}
            if note:
                entry["note"] = note
            if sv:
                entry["subject_version"] = sv
            prior_versions = set(item.get("seen_versions") or [])
            if item.get("subject_version"):
                prior_versions.add(item["subject_version"])
            item.setdefault("seen", []).append(entry)
            item["updated_at"] = ts

            fixed_in = item.get("fixed_in")
            fixed_at = item.get("fixed_in_at")
            can_regress = (
                item["status"] not in OPEN_STATES
                and isinstance(fixed_in, str) and bool(fixed_in.strip())
                and sv is not None
                and self._is_newer_version(sv, fixed_in, prior_versions)
                and not self._is_older_time(event_at, fixed_at)
                and (item["status"] not in ("in_progress", "verifying") or self._linked_work_done(item))
            )
            if sv and sv not in prior_versions:
                item.setdefault("seen_versions", []).append(sv)
            if can_regress:
                prev = item["status"]
                item["status"] = "intake"
                item["auto_start"] = False
                item["regressed_from"] = fixed_in
                # Clear fixed_in/fixed_in_at so a subsequent close without a new fixed_in won't loop.
                for key in ("decided_at", "duplicate_of", "rule_match", "fixed_in", "fixed_in_at",
                            "archived_at", "archived_reason", "reason_code"):
                    item.pop(key, None)
                item["history"].append({
                    "at": ts,
                    "by": by,
                    "state": "intake",
                    "event": "regressed",
                    "from": prev,
                    "fixed_in": fixed_in,
                    "subject_version": sv,
                    "reason": f"regressed in {sv} after fix in {fixed_in}",
                })
                return {**ident(item), "status": "intake", "duplicate_ref": True, "regressed": True,
                        "fixed_in": fixed_in, "subject_version": sv}
            # Archived telemetry without fixed_in reopens if a strictly newer event recurs.
            archived_at = item.get("archived_at")
            can_reopen_archived = (
                item["status"] == "archived"
                and item.get("source") == "telemetry"
                and item.get("reason_code") not in NON_REOPENING_ARCHIVE_REASON_CODES
                and not (isinstance(fixed_in, str) and fixed_in.strip())
                and (event_at is not None and not self._is_older_time(event_at, archived_at))
            )
            if can_reopen_archived:
                item["status"] = "intake"
                item["auto_start"] = False
                for key in ("archived_at", "archived_reason", "decided_at"):
                    item.pop(key, None)
                item["history"].append({
                    "at": ts,
                    "by": by,
                    "state": "intake",
                    "event": "reopened_from_archive",
                    "from": "archived",
                    "reason": f"recurred at {event_at} after archive",
                })
                return {**ident(item), "status": "intake", "duplicate_ref": True, "reopened": True}
            return {**ident(item), "status": item["status"], "duplicate_ref": True}
        return self.mutate(item_id, fn)

    def list(self, statuses, assignees, ready: bool = False, auto_start: bool = False,
             repos: list[str] | None = None, *, bucket: str | None = None,
             view: str | None = None, sources_filter: list[str] | None = None,
             open_hitl: dict[str, tuple] | None = None, reason_code: str | None = None,
             repro_cannot: Callable[[dict], str | None] | None = None,
             escalated_ids: set[str] | None = None,
             pre_release: str | None = None, all_work: bool = False,
             parent: str | None = None, visibility: str | None = None,
             types: list[str] | None = None, include_future: bool = False) -> list[dict]:
        """`open_hitl` maps the id of each open HITL item about a work_item to its `hitl_key`.

        `repro_cannot` says why the autopilot cannot reproduce a bug (None: it can). With it, the decide view
        leaves out the bugs still waiting for their reproduction and puts them in `self.held`.
        `pre_release` filters to items linked to that work_item via `blocks_release` or `warns_release`.
        By default (`view is None` without explicit status/pre_release/parent/reason_code/`include_future`),
        deferred/conditional/pre-release gated items are isolated into `--view future` / `--view snoozed`
        (D-ca425b67 / D-ef6c5ebd)."""
        self.held = []
        if view is not None and view not in VIEWS:
            raise WorkItemError(f"unknown view {view!r}; expected: {', '.join(VIEWS)}", "usage")
        if bucket is not None and bucket not in (*BUCKETS, "all"):
            raise WorkItemError(f"unknown bucket {bucket!r}; expected: {', '.join(BUCKETS)}, all", "usage")

        parent_id: str | None = None
        if parent == "none":
            parent_id = "none"
        elif parent is not None:
            parent_id = self.data.get(parent)["id"]

        pre_map: dict[str, dict] | None = None
        if pre_release is not None:
            collected = collect_pre_release_items(self.data, pre_release)
            pre_map = {e["id"]: e for e in (*collected["hard"], *collected["soft"])}

        effective_ready = ready
        if view == "triage":
            eff_bucket = bucket or DEFAULT_BUCKET
            states = statuses or ["intake", "deferred", "needs_info"]
        elif view == "ready":
            eff_bucket = bucket or DEFAULT_BUCKET
            states = statuses or ["ready"]
            effective_ready = True
        elif view == "waiting":
            eff_bucket = bucket or DEFAULT_BUCKET
            states = statuses or ["needs_info"]
        elif view in ("snoozed", "future"):
            eff_bucket = bucket or DEFAULT_BUCKET
            states = statuses or list(OPEN_STATES)
        elif view == "telemetry":
            eff_bucket = bucket or "telemetry"
            states = statuses or list(OPEN_STATES)
        elif view == "suggestions":
            eff_bucket = bucket or "suggestion"
            states = statuses or list(OPEN_STATES)
        elif view == "archived":
            eff_bucket = bucket or "all"
            states = statuses or ["archived"]
        elif view == "prep":
            eff_bucket = bucket or DEFAULT_BUCKET
            states = statuses or list(PREP_STATES)
            owner = None if all_work else (self.rules or {}).get("owner")
            if not all_work and not owner:
                self.notes.append("--view prep needs an owner in the rules file; returning no items")
                return []
        elif view == "decide":
            eff_bucket = bucket or DEFAULT_BUCKET
            states = statuses or ["intake", "needs_info", "ready"]
            owner = (self.rules or {}).get("owner")
            if not owner:
                self.notes.append("--view decide needs an owner in the rules file; returning no items")
                return []
        else:
            if bucket is not None:
                eff_bucket = bucket
            elif pre_map is not None or reason_code is not None:
                eff_bucket = "all"
            elif sources_filter and all(s == "telemetry" for s in sources_filter):
                eff_bucket = "telemetry"
            elif sources_filter:
                eff_bucket = "all"
            else:
                eff_bucket = DEFAULT_BUCKET
            states = statuses or (["ready"] if ready else list(STATES) if (reason_code or pre_map is not None or parent_id is not None) else list(OPEN_STATES))

        items = [
            i for i in self.all()
            if i["status"] in states
            and (pre_map is None or i["_id"] in pre_map)
            and (eff_bucket == "all" or i.get("bucket") == eff_bucket)
            and (not sources_filter or i.get("source") in sources_filter)
            and (not assignees or i.get("assignee") in assignees)
            and (not auto_start or i.get("auto_start") is True)
            and (not reason_code or i.get("reason_code") == reason_code)
            and (not repos or _repos_match_filter(i.get("repos", []), repos))
            and (not types or i.get("type") in types)
            and (visibility is None or i.get("visibility") == visibility)
            and (parent_id is None
                 or (parent_id == "none" and not i.get("parent"))
                 or i.get("parent") == parent_id)
        ]
        rec_map, blockers = self._enrich_links(items)
        pre_out_map = self._pre_release_links_from(rec_map, items)
        now_iso = now()
        is_tel_source = bool(sources_filter) and all(s == "telemetry" for s in sources_filter)
        isolate_default = (
            view is None
            and not include_future
            and not statuses
            and pre_map is None
            and parent_id is None
            and not reason_code
            and not ready
            and bucket in (None, DEFAULT_BUCKET)
            and not is_tel_source
        )
        out = []
        order_fn = (
            (lambda it: (0 if pre_map[it["_id"]]["open"] else 1,
                         0 if pre_map[it["_id"]]["mode"] == "hard" else 1,
                         sort_key(it)))
            if pre_map is not None else sort_key
        )
        for item in sorted(items, key=order_fn):
            b = blockers.get(item["_id"], [])
            pre_out = pre_out_map.get(item["_id"]) or {}
            pre_links = [*pre_out.get("blocks_release", ()), *pre_out.get("warns_release", ())]
            reasons = gating_reasons(item, b, pre_links, now_iso=now_iso)
            is_overdue = is_overdue_revisit(item, now_iso)
            if effective_ready and not is_ready(item, b, pre_links, now_iso=now_iso):
                continue
            if view == "triage":
                if item["status"] in ("deferred", "needs_info") and not is_overdue:
                    continue
                if reasons:
                    continue
                if is_agent_auto_handled(item, repro_cannot=repro_cannot, escalated_ids=escalated_ids, gated=bool(reasons)):
                    continue
            elif view == "prep":
                if reasons or item.get("status") not in PREP_STATES:
                    continue
                if (not all_work and not (owner_related(item, owner) or open_questions(item))) or prep_state(item) == "fresh":
                    continue
            elif view == "decide":
                if reasons:
                    continue
                if prep_state(item) != "fresh":
                    continue
                if item["status"] == "ready":  # only while it waits for answers, whoever asked for it:
                    if not open_questions(item):  # nothing else would show why it does not start
                        continue
                elif not owner_related(item, owner) or decided_after_prep(item):
                    continue
            elif view == "snoozed":
                non_revisit_gated = [r for r in reasons if r != "revisit"]
                is_snoozed = (
                    (item["status"] == "deferred" and not is_overdue)
                    or bool(non_revisit_gated)
                    or (item["status"] in ("intake", "ready") and "revisit" in reasons)
                )
                if not is_snoozed:
                    continue
            elif view == "future":
                is_future = (
                    (item["status"] in ("deferred", "needs_info") and not is_overdue)
                    or bool(reasons)
                )
                if not is_future:
                    continue
            elif isolate_default:
                if (item["status"] in ("deferred", "needs_info") and not is_overdue) or bool(reasons):
                    continue
            view_item = dict(item)
            if b:
                view_item["blocked_by"] = b
            if pre_out.get("blocks_release"):
                view_item["blocks_release"] = pre_out["blocks_release"]
            if pre_out.get("warns_release"):
                view_item["warns_release"] = pre_out["warns_release"]
            view_item["_gating_reasons"] = reasons
            if repro_cannot is not None or escalated_ids is not None:
                view_item["_agent_auto_handled"] = is_agent_auto_handled(
                    item, repro_cannot=repro_cannot, escalated_ids=escalated_ids, gated=bool(reasons)
                )
            row = brief(view_item)
            if pre_map is not None:
                pe = pre_map[item["_id"]]
                row["mode"] = pe["mode"]
                row["rel"] = pe["rel"]
                row["open"] = pe["open"]
                row["confirmed"] = pe["confirmed"]
            if view == "prep":
                row["prep_state"] = prep_state(item)
                row["prep_kind"] = prep_kind(item)
            elif view == "decide":
                row["offer"] = self.offer(item)
                repro = repro_view(item, repro_cannot)
                if repro:
                    row["repro"] = repro
                if repro_cannot and repro and repro["state"] == REPRO_WAITING:
                    self.held.append(row)
                    continue
                pushed = item["prep"].get("pushed")
                row["prep"] = {"summary": item["prep"].get("summary"), "digest": prep_suggestion(item),
                               "questions": item["prep"].get("questions") or [],
                               # Absolute path of the prep details when they are on this host, else None.
                               "detail": (str(found) if (found := self._prep_detail_file(item["prep"])) else None),
                               "pushed": ({"at": pushed.get("at"), "hitl_id": pushed.get("hitl_id"),
                                           "current": bool((open_hitl or {}).get(pushed.get("hitl_id"))
                                                           == question_key(row, item["prep"]))}
                                          if isinstance(pushed, dict) else None)}
            out.append(row)
        return out

    def prep_eligible(self, ref: str) -> bool:
        """True when `ref` is an unprepped/stale `work` item in PREP_STATES with no gating conditions."""
        item, _ = self.load(ref)
        if ((item.get("bucket") or DEFAULT_BUCKET) != DEFAULT_BUCKET
                or item.get("status") not in PREP_STATES
                or prep_state(item) == "fresh"):
            return False
        rec_map, blockers = self._enrich_links([item])
        pre_out = self._pre_release_links_from(rec_map, [item]).get(item["_id"]) or {}
        pre_links = [*pre_out.get("blocks_release", ()), *pre_out.get("warns_release", ())]
        return not gating_reasons(item, blockers.get(item["_id"]), pre_links)

    def prep_pending(self) -> list[dict]:
        """All `work` items awaiting automatic preprocessing regardless of requester/assignee."""
        import stale_guardrails
        rows = self.list(None, None, view="prep", all_work=True)
        if not rows:
            return []
        rec_map = {
            r["id"]: r for r in self.data.get_many([row["id"] for row in rows])
            if isinstance(r, dict) and r.get("id") and "error" not in r
        }
        out: list[dict] = []
        for row in rows:
            item, _rev = self.load(row["id"])
            graph_dec_refs = stale_guardrails.extract_graph_decision_refs(rec_map.get(row["id"]))
            out.append({
                **ident(item),
                "label": label(ident(item)),
                "status": item["status"],
                "title": item.get("title"),
                "summary": item.get("summary"),
                "type": item.get("type"),
                "repos": list(item.get("repos") or []),
                "requester": item.get("requester"),
                "assignee": item.get("assignee"),
                "source": item.get("source"),
                "ref": item.get("ref"),
                "priority": item.get("priority"),
                "auto_start": item.get("auto_start"),
                "due": item.get("due"),
                "branch": item.get("branch"),
                "links": list(item.get("links") or []),
                **({"stale_decision": list(item["stale_decision"])} if item.get("stale_decision") else {}),
                **({"graph_decision_refs": graph_dec_refs} if graph_dec_refs else {}),
                **({"attachments": list(item["attachments"])} if item.get("attachments") else {}),
                "rule_match": item.get("rule_match"),
                "prep_kind": prep_kind(item),
                "prep_state": prep_state(item),
                "basis": fingerprint(item),
                "received_at": item.get("received_at"),
            })
        return out

    def _kept_item(self, item: dict, digest: dict) -> tuple[str | None, bool]:
        """The suggestion's kept item, and whether it is closed to the report `prep-apply` would attach."""
        target = digest.get("attach_to") or digest.get("duplicate_of")
        if not (digest.get("attach_to") and item.get("ref")):
            return target, False
        return target, self.load(digest["attach_to"])[0]["status"] not in (*OPEN_STATES, "in_progress", "verifying")

    def offer(self, item: dict) -> dict:
        """What the owner can decide on a processed item right now, by the checks `prep-apply` makes."""
        digest = fresh_digest(item)
        try:
            target, closed = self._kept_item(item, digest)
        except (DataError, WorkItemError):
            target, closed = None, False
        blocked, inputs = {}, {}
        for decision in DECISIONS:
            code = blocked_code(item, decision, kind=digest.get("type") or digest.get("kind"),
                                target=bool(target), target_closed=closed)
            suggested = decision == digest.get("decision") or (decision == "duplicate" and target)
            missing = missing_inputs(decision, digest.get("priority") or _decided_priority(item),
                                     digest.get("reason") if suggested else None, asked=bool(open_questions(item)))
            if code:
                blocked[decision] = code
            elif missing:
                inputs[decision] = missing
        choices = [d for d in DECISIONS if d not in blocked]
        return {"choices": choices, "recommended": digest["decision"] if digest.get("decision") in choices else None,
                "blocked": blocked, "inputs": inputs}

    def next(self, assignees: list[str] | None = None, repos: list[str] | None = None) -> dict | None:
        """Top ready auto-start item in priority/due/received order, or None."""
        items = [
            i for i in self.all()
            if i["status"] == "ready"
            and (i.get("bucket") or DEFAULT_BUCKET) == DEFAULT_BUCKET
            and i.get("auto_start") is True
            and (not assignees or i.get("assignee") in assignees)
            and (not repos or _repos_match_filter(i.get("repos", []), repos))
        ]
        rec_map, blockers = self._enrich_links(items)
        pre_out_map = self._pre_release_links_from(rec_map, items)
        now_iso = now()
        for item in sorted(items, key=sort_key):
            pre_out = pre_out_map.get(item["_id"]) or {}
            pre_links = [*pre_out.get("blocks_release", ()), *pre_out.get("warns_release", ())]
            if not is_ready(item, blockers.get(item["_id"], []), pre_links, now_iso=now_iso):
                continue
            out = brief(dict(item, _gating_reasons=[]))
            out["mode"] = "immediate" if item.get("priority") in IMMEDIATE_PRIORITIES else "when_idle"
            if item.get("repos"):
                out["repos"] = item["repos"]
            if item.get("summary"):
                out["summary"] = item["summary"]
            rec = rec_map.get(item["_id"], {})
            derived_ids = [e["dst"] for e in rec.get("links", {}).get("out", []) if e["rel"] == "derived_from"]
            if derived_ids:
                targets = self._fetch_map(derived_ids)
                out["derived_from"] = [ref_summary(targets[d]) for d in derived_ids if d in targets]
            return out
        return None

    def show(
        self,
        ref: str,
        *,
        repro_cannot: Callable[[dict], str | None] | None = None,
        escalated_ids: set[str] | None = None,
    ) -> dict:
        rec = self.data.get(ref)
        if rec["kind"] != "work_item":
            raise WorkItemError(f"{ref} is a {rec['kind']}, not a work_item")
        fb = load_feedback_for(self.data, rec)
        fb_data = fb.get("data") if isinstance(fb, dict) else None
        item, rev = normalize(rec, fb_data)
        out_edges = rec.get("links", {}).get("out", [])
        in_edges = rec.get("links", {}).get("in", [])
        rel_ids = list(dict.fromkeys(
            [e["dst"] for e in out_edges if e["rel"] in LINK_RELS]
            + [e["src"] for e in in_edges if e["rel"] in ("derived_from", "depends_on")]
        ))
        related = self._fetch_map(rel_ids)
        merged_view = merge_sidecar(stored(item), fb_data)
        res = {**merged_view, **ident(item), "rev": rev, "prep_state": prep_state(item)}
        if fb is not None:
            res["feedback_id"] = fb["id"]
        for rel_name in LINK_RELS:
            ids = [e["dst"] for e in out_edges if e["rel"] == rel_name]
            if ids:
                res[rel_name] = [ref_summary(related[i]) for i in ids if i in related]
        for rel_name, key in (("derived_from", "derived"), ("depends_on", "dependents")):
            ids = [e["src"] for e in in_edges if e["rel"] == rel_name]
            if ids:
                res[key] = [ref_summary(related[i]) for i in ids if i in related]
        dep_targets = {e["dst"]: related[e["dst"]] for e in out_edges if e["rel"] == "depends_on" and e["dst"] in related}
        b = self._blockers_from({item["_id"]: rec}, [item], dep_targets).get(item["_id"], [])
        if b:
            res["blocked_by"] = b
        open_pre_links = [
            e["dst"] for e in out_edges
            if e.get("rel") in PRE_RELEASE_RELS and self._is_open_pre_release_target(related.get(e.get("dst")))
        ]
        now_iso = now()
        reasons = gating_reasons(item, b, open_pre_links, now_iso=now_iso)
        if is_overdue_revisit(item, now_iso):
            res["overdue"] = True
        res["gated"] = bool(reasons)
        if reasons:
            res["gating_reasons"] = reasons
        auto_handled = is_agent_auto_handled(
            item, repro_cannot=repro_cannot, escalated_ids=escalated_ids, gated=bool(reasons)
        )
        if auto_handled or (item.get("status") == "intake" and isinstance(item.get("rule_match"), dict)):
            res["agent_auto_handled"] = auto_handled
        if item["status"] == "ready":
            res["ready"] = is_ready(item, b, open_pre_links, now_iso=now_iso)
        return res

    def decide(self, a) -> dict:
        by = (getattr(a, "by", None) or "").strip()
        if not by:
            raise WorkItemError("--by must be non-empty", "usage")
        if a.decision == "accept" and not a.priority:
            raise WorkItemError("accept needs --priority", "usage")
        if a.decision == "duplicate" and not a.duplicate_of:
            raise WorkItemError("duplicate needs --duplicate-of", "usage")
        if a.duplicate_of and a.decision != "duplicate":
            raise WorkItemError("--duplicate-of only goes with --decision duplicate", "usage")
        if a.decision in ("decline", "defer", "duplicate") and not a.reason:
            raise WorkItemError(f"{a.decision} needs --reason", "usage")
        if a.decision == "needs_info" and not a.waiting_on:
            raise WorkItemError("needs_info needs --waiting-on (who has to answer)", "usage")
        if a.waiting_on and a.decision != "needs_info":
            raise WorkItemError("--waiting-on only goes with --decision needs_info", "usage")
        if a.revisit_at and a.decision not in ("defer", "needs_info"):
            raise WorkItemError("--revisit-at only goes with --decision defer or needs_info", "usage")
        if a.repro and a.decision != "accept":
            raise WorkItemError("--repro only goes with --decision accept (or use `work-item repro`)", "usage")
        queue_repro = bool(getattr(a, "queue_repro", False))
        if queue_repro and a.decision != "accept":
            raise WorkItemError("--queue-repro only goes with --decision accept", "usage")
        trigger = parse_trigger(getattr(a, "trigger", None))
        clear_trigger = bool(getattr(a, "clear_trigger", False))
        if trigger and a.decision != "defer":
            raise WorkItemError("--trigger only goes with --decision defer (or use `work-item edit --trigger`)", "usage")
        if clear_trigger and a.decision != "accept":
            raise WorkItemError("--clear-trigger only goes with --decision accept (or use `work-item edit --clear-trigger`)",
                                "usage")
        due = iso_time(a.due, "--due", end_of_day=True) if a.due else None
        revisit = iso_time(a.revisit_at, "--revisit-at") if a.revisit_at else None
        target = None
        if a.duplicate_of:
            target = self.data.get(a.duplicate_of)

        def fn(item):
            raw_fixed = getattr(a, "fixed_in", None)
            if raw_fixed is not None and not str(raw_fixed).strip():
                raise WorkItemError("--fixed-in must be non-empty", "usage")
            fixed_in = str(raw_fixed).strip() if raw_fixed is not None else None
            if (a.decision == "accept" and queue_repro and not a.repro
                    and (item.get("type") or item.get("kind")) == "bug" and not item.get("repro")):
                if item["status"] not in ("intake", "needs_info", "deferred"):
                    raise WorkItemError(f"{label(ident(item))} is {item['status']}; cannot {a.decision}",
                                        "state", {"blocked": "state"})
                ts = now()
                if item["status"] != "intake":
                    item["status"] = "intake"
                    item.pop("waiting_on", None)
                    item.pop("revisit_at", None)
                    item.pop("decided_at", None)
                if item.get("bucket") != DEFAULT_BUCKET:
                    item["bucket"] = DEFAULT_BUCKET
                cleared_trigger = False
                if clear_trigger and "trigger" in item:
                    item.pop("trigger", None)
                    cleared_trigger = True
                if due is not None:
                    item["due"] = due
                if fixed_in:
                    item["fixed_in"] = fixed_in
                    item["fixed_in_at"] = ts
                item["rule_match"] = {
                    "rule": "owner-confirmed",
                    "by": by,
                    "priority": a.priority,
                    "auto_start": bool(a.auto_start),
                    **({"reason": a.reason} if a.reason else {}),
                }
                item["history"].append({
                    "at": ts,
                    "by": by,
                    "event": "queued_for_repro",
                    "priority": a.priority,
                    "auto_start": bool(a.auto_start),
                    **({"reason": a.reason} if a.reason else {}),
                    **({"cleared_trigger": True} if cleared_trigger else {}),
                })
                item["updated_at"] = ts
                return {
                    **ident(item),
                    "status": item["status"],
                    "queued_for_repro": True,
                    "rule_match": dict(item["rule_match"]),
                }
            if item.get("bucket") == "suggestion" and a.decision != "accept" and getattr(a, "auto_start", False):
                raise WorkItemError("suggestion items cannot enable auto_start without being accepted into work",
                                    "usage")
            check_decision(item, a.decision, repro=bool(a.repro), waiting_on=a.waiting_on, target=bool(target))
            if target and target["id"] == item["_id"]:
                raise WorkItemError("a work_item cannot duplicate itself", "usage")
            if a.repro:
                item["repro"] = {"evidence": a.repro, "by": by, "at": now()}
            fields = {"priority": a.priority, "reason": a.reason, "due": due, "revisit_at": revisit,
                      "waiting_on": a.waiting_on, "trigger": trigger,
                      "duplicate_of": target["id"] if target else None}
            if fixed_in:
                fields["fixed_in"] = fixed_in
                item["fixed_in_at"] = now()
            if a.decision == "accept":
                if item.get("bucket") != DEFAULT_BUCKET:
                    fields["bucket"] = DEFAULT_BUCKET
                item.pop("reason_code", None)
                # Re-accepting to change priority keeps an earlier auto_start unless given again.
                keep = item["status"] == "ready" and item.get("auto_start", False)
                fields["auto_start"] = bool(a.auto_start) or keep
                item.pop("rule_match", None)
                if clear_trigger and "trigger" in item:
                    item.pop("trigger", None)
                    fields["cleared_trigger"] = True
            elif item.get("bucket") == "suggestion":
                fields["auto_start"] = False
            transition(item, DECISIONS[a.decision], by, **fields)
            return {**ident(item), "status": item["status"]}

        out = self.mutate(a.id, fn)
        if target:
            self._merge_into(out["id"], target, by)
        return out

    def _merge_into(self, dup_id: str, target: dict, by: str) -> None:
        """The kept side gets the duplicate's source, reports (in feedback sidecar), channel_origin and links."""
        dup, _ = self.load(dup_id)
        if target["kind"] == "work_item":
            def fn(item):
                ts = now()
                entry = {"work_item": dup_id, "source": dup.get("source"), "ref": dup.get("ref"),
                         "links": dup.get("links", []), "at": ts, "by": by}
                if any(m.get("work_item") == dup_id or m.get("intake") == dup_id for m in item.get("merged", [])):
                    return {"_unchanged": True}
                item.setdefault("merged", []).append(entry)
                for url in dup.get("links", []):
                    if url not in item["links"]:
                        item["links"].append(url)
                reports = item.setdefault("reports", [])
                seen_keys = {(r.get("source"), r.get("ref")) for r in reports if r.get("ref")}
                if dup.get("channel_origin") or dup.get("requester"):
                    dkey = (dup.get("source"), dup.get("ref"))
                    if dkey not in seen_keys:
                        rep = {
                            "report_id": "rep-" + hashlib.sha256(f"{dup_id}".encode()).hexdigest()[:10],
                            "source": dup.get("source"),
                            "ref": dup.get("ref"),
                            "requester": dup.get("requester"),
                            "channel_origin": dup.get("channel_origin"),
                            "received_at": dup.get("received_at") or ts,
                            "attached_at": ts,
                            "attached_by": by,
                            "from_duplicate": dup_id,
                        }
                        reports.append({k: v for k, v in rep.items() if v is not None})
                        seen_keys.add(dkey)
                for r in dup.get("reports") or []:
                    rkey = (r.get("source"), r.get("ref"))
                    if r.get("ref") and rkey in seen_keys:
                        continue
                    reports.append(dict(r))
                    if r.get("ref"):
                        seen_keys.add(rkey)
                return {}
            self.mutate(target["id"], fn)
        self.data.link(dup_id, "duplicate_of", target["id"])

    def edit(self, a) -> dict:
        """Change descriptive fields; priority and decisions stay. --review reopens."""
        due = iso_time(a.due, "--due", end_of_day=True) if a.due else None
        trigger = parse_trigger(getattr(a, "trigger", None))
        clear_trigger = bool(getattr(a, "clear_trigger", False))
        if trigger and clear_trigger:
            raise WorkItemError("cannot combine --trigger and --clear-trigger", "usage")
        unblock_delay = parse_unblock_delay(getattr(a, "unblock_delay", None))
        clear_unblock_delay = bool(getattr(a, "clear_unblock_delay", False))
        if unblock_delay and clear_unblock_delay:
            raise WorkItemError("cannot combine --unblock-delay and --clear-unblock-delay", "usage")
        raw_fixed = getattr(a, "fixed_in", None)
        if raw_fixed is not None and not str(raw_fixed).strip():
            raise WorkItemError("--fixed-in must be non-empty", "usage")
        fixed_in = str(raw_fixed).strip() if raw_fixed is not None else None
        wtype = getattr(a, "type", None) or getattr(a, "kind", None)
        raw_parent = getattr(a, "parent", None)
        if raw_parent is not None and raw_parent != "none":
            p_rec = self.data.get(raw_parent)
            if p_rec["kind"] != "work_item":
                raise WorkItemError(f"--parent {raw_parent!r} is a {p_rec['kind']}, not a work_item", "usage")
            parent_val = p_rec["id"]
        elif raw_parent == "none":
            parent_val = ""
        else:
            parent_val = None
        raw_branch = getattr(a, "branch", None)
        branch = None
        if raw_branch is not None:
            b = raw_branch.strip() if isinstance(raw_branch, str) else ""
            if not is_safe_branch_name(b):
                raise WorkItemError("--branch must be a safe non-empty git branch name", "usage")
            branch = b
        raw_links = [x.strip() for x in (getattr(a, "link", None) or []) if isinstance(x, str) and x.strip()]
        raw_attachments = list(getattr(a, "attachment", None) or getattr(a, "attachments", None) or [])
        local_att_paths, dict_att_entries = self._validate_attachments_input(raw_attachments)
        if local_att_paths and self._state_root() is None:
            raise WorkItemError("cannot store local attachments without state_root", "usage")
        if not any((a.title, wtype, a.repo, branch, due, a.assignee, a.note, trigger, clear_trigger,
                    unblock_delay, clear_unblock_delay, fixed_in, parent_val is not None, raw_links, raw_attachments)):
            raise WorkItemError("edit needs at least one of --title, --type, --repo, --branch, --due, --assignee, --note, "
                                "--link, --attachment, --trigger, --clear-trigger, --unblock-delay, --clear-unblock-delay, "
                                "--parent or --fixed-in", "usage")

        def fn(item):
            only_fixed_in = bool(fixed_in) and not any(
                (a.title, wtype, a.repo, branch, due, a.assignee, a.note, trigger, clear_trigger,
                 unblock_delay, clear_unblock_delay, a.review, parent_val is not None, raw_links, raw_attachments)
            )
            in_flight = item["status"] in ("in_progress", "verifying")
            linked_metadata_only = in_flight and not any((
                a.title is not None, wtype is not None, due is not None, a.assignee is not None,
                getattr(a, "trigger", None) is not None, bool(clear_trigger),
                getattr(a, "unblock_delay", None) is not None, bool(clear_unblock_delay),
                bool(a.review), parent_val is not None,
            ))
            # New information on a bug whose one repro attempt gave no reproduction allows one more attempt,
            # also when it was declined for that.
            retry = bool(a.review and (a.note or "").strip() and item.get("repro_attempt") and not item.get("repro")
                         and (item["status"] in EDITABLE or auto_declined(item)))
            if in_flight and not linked_metadata_only:
                raise WorkItemError(
                    f"{label(ident(item))} is {item['status']}; only --repo, --branch, --note, --link, --attachment or --fixed-in can be edited on {item['status']} items",
                    "state",
                )
            if item["status"] not in EDITABLE and not only_fixed_in and not linked_metadata_only and not retry:
                hint = f"; reopen it with `{reopen_command(ident(item))}`" if auto_declined(item) else ""
                raise WorkItemError(f"{label(ident(item))} is {item['status']}; only intake, needs_info, ready or "
                                    f"deferred items can be edited{hint}", "state")
            ref = a.source_ref or "manual"
            pre_item = dict(item)
            changed = []
            for field, value in (("title", a.title), ("type", wtype), ("repos", a.repo), ("branch", branch),
                                 ("due", due), ("assignee", a.assignee), ("trigger", trigger),
                                 ("unblock_delay", unblock_delay), ("fixed_in", fixed_in)):
                if value and item.get(field) != value:
                    item[field] = value
                    if field == "fixed_in":
                        item["fixed_in_at"] = now()
                    if field == "unblock_delay":
                        item.pop("unblock_delay_anchor", None)
                        item.pop("unblock_delay_applied_at", None)
                    changed.append(field)
            if raw_links:
                cur_links = list(item.get("links") or [])
                added_link = False
                for url in raw_links:
                    if url not in cur_links:
                        cur_links.append(url)
                        added_link = True
                if added_link:
                    item["links"] = cur_links
                    changed.append("links")
            if raw_attachments:
                ingested_atts = self._ingest_attachments(
                    item.get("_alias") or item["_id"], local_att_paths, dict_att_entries, origin="local",
                )
                if ingested_atts:
                    cur_atts = list(item.get("attachments") or [])
                    merged_atts = media_mod.merge_attachments(cur_atts, ingested_atts)
                    if merged_atts != cur_atts:
                        item["attachments"] = merged_atts
                        changed.append("attachments")
            if "branch" in changed or "repos" in changed:
                # Validate post-edit stage first; guard pre-edit derivation so repairing a conflicting legacy record succeeds.
                try:
                    post_stage = store_model.derive_stage("work_item", item)
                except store_model.ModelError as exc:
                    raise WorkItemError(str(exc), exc.code) from exc
                try:
                    pre_stage = store_model.derive_stage("work_item", pre_item)
                except store_model.ModelError:
                    pre_stage = "__conflict__"
                if pre_stage is not None or post_stage is not None:
                    item.pop("stage", None)
            if parent_val == "":
                if item.pop("parent", None) is not None:
                    changed.append("parent")
            elif parent_val is not None and item.get("parent") != parent_val:
                item["parent"] = parent_val
                changed.append("parent")
            if clear_trigger and "trigger" in item:
                item.pop("trigger", None)
                changed.append("trigger")
            if clear_unblock_delay and "unblock_delay" in item:
                item.pop("unblock_delay", None)
                item.pop("unblock_delay_anchor", None)
                item.pop("unblock_delay_applied_at", None)
                changed.append("unblock_delay")
            if a.note:
                stamp = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
                item["summary"] = f"{item.get('summary') or ''}\n\nAdded ({stamp}, {ref}): {a.note}".lstrip("\n")
                changed.append("summary")
            if not changed:
                return {**ident(item), "status": item["status"], "edited": [],
                        "_unchanged": True}
            ts = now()
            item["updated_at"] = ts
            entry = {"at": ts, "by": a.by, "edit": changed, "ref": ref}
            if retry:
                attempt = item.pop("repro_attempt")
                item["repro_released"] = [*(item.get("repro_released") or []), attempt["run_id"]]
                entry["repro_attempt"] = attempt
            if a.review and item["status"] in ("ready", "deferred", "needs_info", "declined"):
                entry.update(state="intake", reason="reopened after edit", **{"from": item["status"]})
                item.update(status="intake", auto_start=False)
                for key in ("revisit_at", "decided_at", "duplicate_of", "waiting_on", "rule_match", "reason_code"):
                    item.pop(key, None)
            if item.get("bucket") == "suggestion":
                item["auto_start"] = False
            item["history"].append(entry)
            return {**ident(item), "status": item["status"], "edited": changed,
                    **({"repro_retry": True} if retry else {})}

        out = self.mutate(a.id, fn)
        out.pop("_unchanged", None)
        return out

    def _is_active_linked(self, item: dict) -> bool:
        """True when an `in_progress`/`verifying` work item is still active (not all child work closed)."""
        if item.get("status") not in ("in_progress", "verifying"):
            return False
        return not self._linked_work_done(item)

    def auto_dedup_item(
        self,
        item_id: str,
        *,
        target: str | None = None,
        attach_to: str | None = None,
        reason: str | None = None,
        by: str = "autopilot:dedup",
        _candidates: list[dict] | None = None,
    ) -> dict | None:
        """Mark a non-ready/non-started work item duplicate if an explicit or structural match is valid."""
        item, _ = self.load(item_id)
        if (item["status"] not in ("intake", "needs_info", "deferred")
                or (item.get("bucket") or DEFAULT_BUCKET) != "work"):
            return None
        if target is None:
            match = find_structural_duplicate(
                item,
                _candidates if _candidates is not None else self.own_project_items(),
                active_linked=self._is_active_linked,
            )
            if match is None:
                return None
            target_item = match["target"]
            match_type = match["match_type"]
            eff_reason = reason or match["reason"]
            eff_attach = bool(item.get("ref") and item.get("source"))
        else:
            try:
                target_rec = self.data.get(target)
            except DataError:
                return None
            if target_rec.get("kind") != "work_item" or target_rec["id"] == item["_id"]:
                return None
            target_fb = load_feedback_for(self.data, target_rec)
            target_item, _ = normalize(target_rec, target_fb.get("data") if target_fb else None)
            if target_item["status"] not in (*OPEN_STATES, "in_progress", "verifying"):
                return None
            if target_item["status"] in ("in_progress", "verifying") and not self._is_active_linked(target_item):
                return None
            match_type = "prep"
            eff_reason = reason or f"high-confidence duplicate of {label(ident(target_item))}"
            eff_attach = bool(attach_to and item.get("ref") and item.get("source"))

        if eff_attach:
            try:
                self.attach_report(
                    target_item["_id"], source=item["source"], report_ref=item["ref"],
                    requester=item.get("requester"), channel_origin=item.get("channel_origin"),
                    received_at=item.get("received_at"), by=by,
                )
            except WorkItemError:
                pass

        self.decide(SimpleNamespace(
            id=item["_id"], decision="duplicate", by=by, priority=None, reason=eff_reason,
            duplicate_of=target_item["_id"], auto_start=False, due=None, revisit_at=None,
            trigger=None, clear_trigger=False, waiting_on=None, repro=None, fixed_in=None,
            queue_repro=False,
        ))
        return {
            **ident(item),
            "ref": label(ident(item)),
            "target": target_item["_id"],
            "target_ref": label(ident(target_item)),
            "match_type": match_type,
            "reason": eff_reason,
        }

    def auto_dedup_structural(self, *, by: str = "autopilot:dedup") -> list[dict]:
        """Scan `intake` work items and auto-dedup any deterministic cross-reference matches."""
        deduped: list[dict] = []
        all_items = [i for i in self.all() if self._in_own_project(i)]
        candidates = list(all_items)
        by_id = {c["_id"]: c for c in candidates}
        new_items = [
            i for i in sorted(all_items, key=sort_key)
            if i["status"] == "intake" and (i.get("bucket") or DEFAULT_BUCKET) == "work"
        ]
        for item in new_items:
            if find_structural_duplicate(item, candidates, active_linked=self._is_active_linked) is None:
                continue
            res = self.auto_dedup_item(item["_id"], by=by, _candidates=candidates)
            if res is not None:
                item["status"] = "duplicate"
                target_item = by_id.get(res.get("target"))
                if target_item is not None:
                    target_links = target_item.setdefault("links", [])
                    for url in item.get("links") or []:
                        if url not in target_links:
                            target_links.append(url)
                deduped.append(res)
        return deduped

    def auto_link_parents(
        self,
        *,
        by: str = "autopilot:parent",
        dry_run: bool = False,
    ) -> list[dict]:
        """Scan work items missing `parent` and link deterministic structural parent matches."""
        all_items = self.all()
        parent_map = {
            i["_id"]: i["parent"]
            for i in all_items
            if i.get("_id") and i.get("parent")
        }
        linked: list[dict] = []
        for item in sorted(all_items, key=sort_key):
            match = find_structural_parent(item, all_items, parent_map=parent_map)
            if match is None:
                continue
            target = match["target"]
            target_id = target["_id"]
            row = {
                **ident(item),
                "ref": label(ident(item)),
                "parent": target_id,
                "parent_ref": label(ident(target)),
                "match_type": match["match_type"],
                "matched": match["matched"],
                "reason": match["reason"],
            }
            if dry_run:
                row["dry_run"] = True
                linked.append(row)
                continue

            def _apply_parent(cur: dict, _pid: str = target_id, _m: dict = match, _pref: str = row["parent_ref"]):
                if cur.get("parent"):
                    return {"_unchanged": True}
                cur["parent"] = _pid
                cur.setdefault("history", []).append({
                    "at": now(),
                    "by": by,
                    "event": "parent_linked",
                    "parent": _pid,
                    "parent_ref": _pref,
                    "match_type": _m["match_type"],
                    "reason": _m["reason"],
                })
                return {"parent": _pid}

            self.mutate(item["_id"], _apply_parent)
            parent_map[item["_id"]] = target_id
            item["parent"] = target_id
            linked.append(row)
        return linked

    def complete(self, a) -> dict:
        """Finish a small ready item directly as `done`."""
        result = (a.result or "").strip()
        if not result:
            raise WorkItemError("complete needs a non-empty --result", "usage")

        def fn(item):
            if (item.get("bucket") or DEFAULT_BUCKET) == "suggestion":
                raise WorkItemError(
                    f"{label(ident(item))} is in bucket 'suggestion'; accept it into 'work' before completing",
                    "state",
                )
            if item["status"] not in ("ready", "in_progress", "verifying"):
                raise WorkItemError(f"{label(ident(item))} is {item['status']}; only ready/in_progress/verifying items can be completed",
                                    "state")
            if (item.get("type") or item.get("kind")) == "bug" and item["status"] == "ready":
                raise WorkItemError("a bug follows the bug workflow and must start work before completing",
                                    "gate")
            transition(item, "done", a.by, result=result)
            return {**ident(item), "status": "done", "done_at": item["done_at"], "result": result}

        return self.mutate(a.id, fn)

    def close_nothing_to_do(self, ref: str, *, by: str, summary: str, evidence: str,
                            reason_code: str = ALREADY_IMPLEMENTED,
                            allowed_statuses: tuple[str, ...] | None = None,
                            reject_stale_decision: bool = False,
                            expected_basis: str | None = None) -> dict:
        """Close an already-landed work item cleanly as `done` (`nothing_to_do`)."""
        clean_summary = (summary or "").strip()
        clean_evidence = (evidence or "").strip()
        if not clean_summary:
            raise WorkItemError("close_nothing_to_do needs a non-empty summary", "usage")
        result = f"{clean_summary} (Evidence: {clean_evidence})" if clean_evidence else clean_summary
        allowed = allowed_statuses if allowed_statuses is not None else ("intake", "needs_info", "ready", "in_progress", "verifying")

        def fn(item):
            if item["status"] not in allowed:
                return {"_unchanged": True, **ident(item), "status": item["status"], "closed": False}
            if reject_stale_decision and item.get("stale_decision"):
                return {"_unchanged": True, **ident(item), "status": item["status"],
                        "closed": False, "reason": "stale_decision"}
            if expected_basis is not None and fingerprint(item) != expected_basis:
                return {"_unchanged": True, **ident(item), "status": item["status"],
                        "closed": False, "reason": "basis_changed"}
            ts = now()
            item["auto_start"] = False
            item["reason_code"] = reason_code
            transition(item, "done", by, at=ts, result=result, reason_code=reason_code)
            item["history"].append({
                "at": ts, "by": by, "event": "nothing_to_do_closed",
                "reason_code": reason_code, **({"evidence": clean_evidence[:300]} if clean_evidence else {}),
            })
            return {**ident(item), "status": "done", "done_at": item["done_at"],
                    "reason_code": reason_code, "result": result, "closed": True}

        return self.mutate(ref, fn)

    def mark_stale_decision(self, ref: str, *, entries: list[dict], by: str = "loome:decision-sync",
                            invalidate_prep: bool = True) -> dict:
        """Record superseded/revised decision conflicts on an item and strip `auto_start`."""
        import stale_guardrails
        ts = now()

        def fn(item):
            patch, info = stale_guardrails.build_stale_decision_patch(
                item, entries, by=by, invalidate_prep=invalidate_prep, now_iso=ts,
            )
            if patch is None or info is None:
                return {"_unchanged": True, **ident(item), "changed": False}
            item.update(patch)
            return {**ident(item), "changed": True, **info}

        return self.mutate(ref, fn)

    def create_cleanup_followups(self, parent_ref: str, cleanups: list[dict], *,
                                 by: str = "autopilot:cleanup_followup") -> list[dict]:
        """Create deduplicated derived `intake` cleanup items from a `nothing_to_do` run."""
        import run_outcome
        if not cleanups:
            return []
        parent_item, _ = self.load(parent_ref)
        parent_id = parent_item["_id"]
        parent_label = label(ident(parent_item))
        open_titles = {
            " ".join(str(i.get("title") or "").casefold().split())
            for i in self.all()
            if i.get("status") in (*OPEN_STATES, "in_progress", "verifying") and i.get("title")
        }
        created: list[dict] = []
        for entry in cleanups[:run_outcome.MAX_FOLLOW_UPS]:
            if not isinstance(entry, dict):
                continue
            title = " ".join(str(entry.get("title") or "").split()).strip()
            if not title:
                continue
            norm_title = title.casefold()
            if norm_title in open_titles:
                continue
            open_titles.add(norm_title)
            slug_hash = hashlib.sha256(norm_title.encode("utf-8")).hexdigest()[:10]
            ref_id = f"cleanup:{parent_id}:{slug_hash}"
            summary_parts = []
            if entry.get("summary"):
                summary_parts.append(str(entry["summary"]).strip())
            if entry.get("reason"):
                summary_parts.append(f"Reason: {str(entry['reason']).strip()}")
            rel_decs = [str(r).strip() for r in (entry.get("related_decisions") or []) if isinstance(r, str) and r.strip()]
            if rel_decs:
                summary_parts.append(f"Related decisions: {', '.join(rel_decs)}")
            summary_parts.append(f"Derived from {parent_label} during nothing_to_do cleanup separation.")
            derived_refs = [parent_id]
            for dref in rel_decs:
                try:
                    drec = self.data.get(dref)
                    if drec.get("kind") in LINK_TARGETS["derived_from"] and drec["id"] not in derived_refs:
                        derived_refs.append(drec["id"])
                except DataError:
                    bare = dref.split("/", 1)[1] if "/" in dref else ""
                    if bare:
                        try:
                            drec = self.data.get(bare)
                            if drec.get("kind") in LINK_TARGETS["derived_from"] and drec["id"] not in derived_refs:
                                derived_refs.append(drec["id"])
                        except DataError:
                            pass
            raw_repos = [
                str(r).strip() for r in (entry.get("repos") or parent_item.get("repos") or [])
                if isinstance(r, str) and r.strip()
            ]
            repos = list(dict.fromkeys(raw_repos))
            res = self.add(SimpleNamespace(
                source="other", ref=ref_id, title=title, summary="\n".join(summary_parts),
                requester=parent_item.get("requester"), assignee=None, type="chore",
                parent=None, visibility="private", status="intake", repo=repos,
                priority="P3", link=[], attachment=[], received_at=None, due=None,
                trigger=None, derived_from=derived_refs, depends_on=[],
                blocks_release=[], warns_release=[], blocks_completion=[],
                unblock_delay=None, pre_release=[], pre_release_mode=None,
                subject_version=None, bucket="work", channel_origin=None, callback=[],
                input_id=None, by=by,
            ), skip_rules=True)
            if res.get("duplicate_ref") is True:
                continue
            def _stamp_origin(cur, _by=by):
                if cur.get("origin_source") == _by:
                    return {"_unchanged": True}
                cur["origin_source"] = _by
                return {"ok": True}
            self.mutate(res["id"], _stamp_origin)
            created.append({**res, "ref": label(res), "title": title})
        return created

    def _cleanup_pre_release_modes_after_unlink(self, src_id: str) -> None:
        after_rec = self.data.get(src_id)
        remaining_dsts = {
            e["dst"] for e in after_rec.get("links", {}).get("out", [])
            if e["rel"] in PRE_RELEASE_RELS
        }

        def cleanup_fn(cur):
            has_meta = any(
                k in cur for k in (
                    "pre_release_modes", "pre_release_mode_source",
                    "pre_release_mode_confirmed", "pre_release_mode_reason",
                )
            )
            if not has_meta:
                return {"_unchanged": True}
            before = json.dumps(stored(cur), sort_keys=True, ensure_ascii=False)
            if not remaining_dsts:
                cur.pop("pre_release_modes", None)
                _sync_pre_release_summary(cur)
            else:
                modes = _ensure_pre_release_modes(cur, list(remaining_dsts))
                modes = {k: v for k, v in modes.items() if k in remaining_dsts}
                cur["pre_release_modes"] = modes
                _sync_pre_release_summary(cur)
            if json.dumps(stored(cur), sort_keys=True, ensure_ascii=False) == before:
                return {"_unchanged": True}
            cur["updated_at"] = now()
            return {}

        self.mutate(src_id, cleanup_fn)

    def link(self, a, remove: bool = False) -> dict:
        """Add or remove a typed relationship from a work_item.

        For pre-release relations (`blocks_release` / `warns_release`), linking creates the new edge
        before removing any opposite pre-release relation between the same `(src, dst)`, confirms
        the mode explicitly for that target work_item, and reports `replaced_rel` when switched.
        """
        src_rec = self.data.get(a.id)
        if src_rec["kind"] != "work_item":
            raise WorkItemError(f"{a.id} is a {src_rec['kind']}, not a work_item")
        src, _ = normalize(src_rec)
        target = self._validate_target(a.rel, a.target, src_id=src["_id"])
        out_edges = src_rec.get("links", {}).get("out", [])
        if not remove and a.rel == "depends_on" and target["kind"] == "work_item":
            if self._has_dep_path(target["id"], src["_id"]):
                raise WorkItemError(f"dependency cycle: {label(target)} already depends on {label(ident(src))}",
                                    "invalid")
        if not remove and a.rel == "blocks_release":
            self._check_no_release_self_deadlock(src, src_rec, target)
        raw_delay = getattr(a, "unblock_delay", None)
        delay_val = parse_unblock_delay(raw_delay) if raw_delay is not None else None
        if delay_val is not None and (remove or a.rel != "depends_on"):
            raise WorkItemError("--unblock-delay is only supported when adding a depends_on link", "usage")
        if remove:
            res = self.data.unlink(src["_id"], a.rel, target["id"])
            if a.rel in PRE_RELEASE_RELS:
                self._cleanup_pre_release_modes_after_unlink(src["_id"])
            return {**ident(src), "rel": a.rel, "target": ref_summary(target), "changed": res["changed"]}

        res = self.data.link(src["_id"], a.rel, target["id"])
        replaced_rel: str | None = None
        if a.rel in PRE_RELEASE_RELS:
            opposite = "warns_release" if a.rel == "blocks_release" else "blocks_release"
            if any(e["rel"] == opposite and e["dst"] == target["id"] for e in out_edges):
                if self.data.unlink(src["_id"], opposite, target["id"]).get("changed"):
                    replaced_rel = opposite
        out = {**ident(src), "rel": a.rel, "target": ref_summary(target), "changed": res["changed"]}
        if delay_val is not None:
            def delay_fn(cur):
                if cur.get("unblock_delay") == delay_val:
                    return {"_unchanged": True}
                ts = now()
                cur["unblock_delay"] = delay_val
                cur.pop("unblock_delay_anchor", None)
                cur.pop("unblock_delay_applied_at", None)
                cur["updated_at"] = ts
                cur["history"].append({"at": ts, "by": "agent", "event": "unblock_delay_set",
                                       "unblock_delay": delay_val, "target": target["id"]})
                return {}
            self.mutate(src["_id"], delay_fn)
            out["unblock_delay"] = delay_val
        if a.rel in PRE_RELEASE_RELS:
            existing_pre_dsts = [e["dst"] for e in out_edges if e["rel"] in PRE_RELEASE_RELS]

            def confirm_fn(cur):
                modes = _ensure_pre_release_modes(cur, existing_pre_dsts)
                cur_entry = modes.get(target["id"])
                already_confirmed = (
                    isinstance(cur_entry, dict)
                    and cur_entry.get("confirmed") is True
                    and cur_entry.get("source") == "explicit"
                    and "reason" not in cur_entry
                )
                if already_confirmed and not res["changed"] and not replaced_rel:
                    before = json.dumps(stored(cur), sort_keys=True, ensure_ascii=False)
                    cur["pre_release_modes"] = modes
                    _sync_pre_release_summary(cur)
                    if json.dumps(stored(cur), sort_keys=True, ensure_ascii=False) == before:
                        return {"_unchanged": True}
                    cur["updated_at"] = now()
                    return {}
                ts = now()
                modes[target["id"]] = {"source": "explicit", "confirmed": True}
                cur["pre_release_modes"] = modes
                _sync_pre_release_summary(cur)
                cur["updated_at"] = ts
                entry = {"at": ts, "by": "agent", "event": "pre_release_linked", "rel": a.rel,
                         "mode": REL_TO_MODE[a.rel], "target": target["id"]}
                if replaced_rel:
                    entry["replaced_rel"] = replaced_rel
                cur["history"].append(entry)
                return {}
            self.mutate(src["_id"], confirm_fn)
            out["mode"] = REL_TO_MODE[a.rel]
            out["confirmed"] = True
            if replaced_rel:
                out["replaced_rel"] = replaced_rel
        return out

    def repro(self, a) -> dict:
        """Record a reproduction (a script, a failing test, the environment); re-apply rules."""
        def fn(item):
            if item["status"] not in OPEN_STATES:
                raise WorkItemError(f"{label(ident(item))} is {item['status']}; it is no longer open", "state")
            rule = self._reproduced(item, {"evidence": a.evidence, "by": a.by, "at": now()})
            return {**ident(item), "status": item["status"], "rule": rule}
        return self.mutate(a.id, fn)

    def _reproduced(self, item: dict, repro: dict) -> str | None:
        item["repro"] = repro
        item["history"].append({"at": repro["at"], "by": repro["by"], "state": item["status"],
                                "repro": repro["evidence"]})
        item["updated_at"] = repro["at"]
        rule = None
        if item["status"] == "intake":
            pending = item.get("rule_match")
            if isinstance(pending, dict) and pending.get("by"):
                item.pop("rule_match", None)
                transition(item, "ready", pending["by"], priority=pending["priority"],
                           auto_start=bool(pending.get("auto_start")),
                           reason=pending.get("reason"), from_queue_repro=True)
                return pending.get("rule") or "owner-confirmed"
            rule = apply_rules(item, self.rules)
            if (rule is None and isinstance(pending, dict) and pending.get("action") != "triage"
                    and pending.get("priority") and not self.rules):
                item.pop("rule_match", None)
                transition(item, "ready", f"rule:{pending['rule']}", priority=pending["priority"],
                           auto_start=pending["auto_start"], reason=f"matched rule {pending['rule']}")
                rule = pending["rule"]
        return rule

    def other_reporters(self, item: dict) -> list[str]:
        """Who raised or reported the item besides the owner (by username, display name or channel)."""
        owner = (self.rules or {}).get("owner")
        names = [item.get("requester")] + [r.get("requester") or r.get("display_name") or r.get("source")
                                           for r in item.get("reports") or []]
        return list(dict.fromkeys(n for n in names if n and n != owner))

    def repro_result(self, ref: str, result: dict, *, by: str,
                     repos: list[str] | None = None, branch: str | None = None) -> dict:
        outcome = result.get("outcome")
        if outcome not in REPRO_OUTCOMES or not result.get("run_id"):
            raise WorkItemError("a repro result needs a known outcome and its run id", "usage")

        def fn(item):
            owner = (self.rules or {}).get("owner")
            out = {**ident(item), "asks_owner": bool(owner and owner_related(item, owner))}
            if (item["status"] not in OPEN_STATES or item.get("repro")
                    or item.get("repro_attempt") or result["run_id"] in (item.get("repro_released") or [])):
                return {**out, "status": item["status"], "recorded": False, "asks_owner": True, "_unchanged": True}
            unchanged = result.get("basis") == repro_basis(item) and item["status"] in ("intake", "needs_info")
            ts = now()
            backfilled: dict[str, object] = {}
            if outcome in ("reproduced", "blocked"):
                raw_repos = repos if repos is not None else result.get("repos")
                clean_repos = (
                    list(dict.fromkeys(r.strip() for r in raw_repos if isinstance(r, str) and r.strip()))
                    if isinstance(raw_repos, list) else []
                )
                raw_branch = branch if branch is not None else result.get("branch")
                clean_branch = raw_branch.strip() if isinstance(raw_branch, str) else ""
                if clean_repos and not item.get("repos"):
                    try:
                        cand_stage = store_model.derive_stage("work_item", {**item, "repos": clean_repos})
                    except store_model.ModelError:
                        cand_stage = None
                    else:
                        item["repos"] = clean_repos
                        backfilled["repos"] = clean_repos
                        if cand_stage is not None:
                            item.pop("stage", None)
                if clean_branch and is_safe_branch_name(clean_branch) and not item.get("branch"):
                    try:
                        cand_stage = store_model.derive_stage("work_item", {**item, "branch": clean_branch})
                    except store_model.ModelError:
                        cand_stage = None
                    else:
                        item["branch"] = clean_branch
                        backfilled["branch"] = clean_branch
                        if cand_stage is not None:
                            item.pop("stage", None)
            attempt = {k: v for k, v in result.items() if v and k != "basis"}
            attempt.update(at=ts, by=by)
            if outcome == "reproduced":
                attempt.pop("outcome")
                self._reproduced(item, attempt)
                if backfilled:
                    item["history"].append({"at": ts, "by": by, "event": "repro_backfilled",
                                            "run_id": result["run_id"], **backfilled})
                return {**out, "status": item["status"], "recorded": True}
            item["repro_attempt"] = attempt
            item["updated_at"] = ts
            item["history"].append({"at": ts, "by": by, "event": "repro_attempted", "outcome": outcome,
                                    "run_id": result["run_id"], **backfilled})
            if outcome == "not_reproduced" and unchanged:
                others = self.other_reporters(item)
                if others:
                    attempt["reporters_not_told"] = others
                transition(item, "declined", by, at=ts, reason_code=CANNOT_REPRODUCE,
                           reason=f"the repro run {result['run_id']} could not reproduce it")
            return {**out, "status": item["status"], "recorded": True}
        return self.mutate(ref, fn)

    def mark_announced(self, ref: str, at: str) -> None:
        """The owner has been told that this bug was declined automatically (one overview line)."""
        def fn(item):
            attempt = item.setdefault("repro_attempt", {})
            if not auto_declined(item) or attempt.get("announced_at"):
                return {"_unchanged": True}
            attempt["announced_at"] = at
            return {}
        self.mutate(ref, fn)

    def split_children(self, parent_ref: str, subtasks: list[dict], *, by: str = "autopilot") -> list[dict]:
        """Create up to 5 bounded child work_items under `parent_ref`.

        Inherits `auto_start` ONLY when the parent item already has `auto_start=True` and is in
        bucket `work`. Bug children always stay `intake` with `auto_start=False` until reproduced.
        """
        parent, _ = self.load(parent_ref)
        parent_id = parent["_id"]
        parent_bucket = parent.get("bucket") or DEFAULT_BUCKET
        is_suggestion = parent_bucket == "suggestion"
        parent_auto_start = False if is_suggestion else bool(parent.get("auto_start"))
        parent_priority = parent.get("priority") or ("P3" if is_suggestion else "P2")
        parent_status = (
            "intake" if is_suggestion else
            ("ready" if parent_auto_start or parent.get("status") in ("ready", "in_progress", "verifying") else "intake")
        )
        parent_vis = "private" if is_suggestion else ("shared" if parent.get("visibility") == "shared" else "private")
        split_nonce = uuid.uuid4().hex[:8]
        created: list[dict] = []
        prev_id: str | None = None
        for idx, sub in enumerate((subtasks or [])[:5], 1):
            if not isinstance(sub, dict):
                continue
            title = str(sub.get("title") or "").strip()[:240]
            if not title:
                continue
            stype = sub.get("type") if sub.get("type") in TYPES else "task"
            child_status = "intake" if stype == "bug" else parent_status
            child_auto_start = False if stype == "bug" else parent_auto_start
            repos = [str(r).strip() for r in (sub.get("repos") or []) if isinstance(r, str) and r.strip()]
            if not repos:
                repos = list(parent.get("repos") or [])
            acc = [str(a).strip()[:500] for a in (sub.get("acceptance") or []) if isinstance(a, str) and a.strip()]
            if not acc:
                acc = [f"Complete subtask: {title}"]
            child_ns = SimpleNamespace(
                source="manual",
                ref=f"split:{parent_id}:{split_nonce}:{idx}",
                title=title,
                summary=f"Split from {label(ident(parent))}",
                requester=by,
                assignee=parent.get("assignee"),
                type=stype,
                kind=None,
                repo=repos,
                priority=parent_priority,
                link=[],
                received_at=None,
                due=None,
                trigger=None,
                parent=parent_id,
                bucket=parent_bucket,
                visibility=parent_vis,
                status=child_status,
                auto_start=child_auto_start,
                by=by,
                depends_on=[prev_id] if (sub.get("depends_on_prev") and prev_id) else [],
                derived_from=[parent_id],
            )
            res = self.add(child_ns)
            child_id = res["id"]

            def _init_child(it: dict, _acc: list[str] = acc, _as: bool = child_auto_start) -> dict:
                it["acceptance"] = _acc
                it["auto_start"] = _as
                return {}

            self.mutate(child_id, _init_child)
            prev_id = child_id
            created.append({
                "id": child_id,
                "alias": res.get("alias"),
                "title": title,
                "auto_start": child_auto_start,
                "status": child_status,
                "bucket": parent_bucket,
            })
        return created

    def start(self, a, workdir_root: Path | None, root: Path | None = None) -> dict:
        """Start a ready work_item: promote in place to `shared` + `in_progress`, or attach under `--parent`."""
        src_rec = self.data.get(a.id)
        if src_rec["kind"] != "work_item":
            raise WorkItemError(f"{a.id} is a {src_rec['kind']}, not a work_item")
        fb = load_feedback_for(self.data, src_rec)
        item, _ = normalize(src_rec, fb.get("data") if fb else None)
        if item["status"] not in ("ready", "in_progress", "verifying"):
            raise WorkItemError(f"{label(ident(item))} is {item['status']}; only ready items can start", "state")
        if (item.get("bucket") or DEFAULT_BUCKET) == "suggestion":
            raise WorkItemError(
                f"{label(ident(item))} is in bucket 'suggestion'; accept it into 'work' before starting",
                "state",
            )
        if (item.get("type") or item.get("kind")) == "bug" and not item.get("repro"):
            raise WorkItemError("a bug starts only with a reproduction on record", "gate")
        parent_ref = getattr(a, "parent", None)
        key = getattr(a, "key", None)
        if key is not None and ("/" in key or key.startswith(".") or not key.strip()):
            raise WorkItemError(f"bad requirement key {key!r}", "usage")
        parent_rec = None
        if parent_ref:
            parent_rec = self.data.get(parent_ref)
            if parent_rec["kind"] != "work_item":
                raise WorkItemError(f"--parent {parent_ref!r} is a {parent_rec['kind']}, not a work_item", "usage")
            if parent_rec["id"] == item["_id"]:
                raise WorkItemError("a work_item cannot be its own parent", "usage")
        blocked_release_ids = {
            e["dst"] for e in src_rec.get("links", {}).get("out", []) if e["rel"] == "blocks_release"
        }
        if parent_rec and parent_rec["id"] in blocked_release_ids:
            # Fine for a child work item under a parent? Actually allowed unless self-deadlock on the same node.
            pass
        workdir = (workdir_root / key) if (key and workdir_root) else None
        ext_refs = getattr(a, "external_ref", None)
        title_override = getattr(a, "title", None)
        target_status = getattr(a, "status", None) or "in_progress"
        if target_status not in ("in_progress", "verifying", "ready"):
            target_status = "in_progress"

        def fn(cur):
            if title_override:
                cur["title"] = title_override
            if parent_rec is not None:
                cur["parent"] = parent_rec["id"]
            if key:
                legacy = list(cur.get("legacy") or [])
                if key not in legacy:
                    legacy.append(key)
                cur["legacy"] = legacy
            if workdir:
                cur["workdir"] = portable(workdir, root)
            if ext_refs:
                cur["external_refs"] = list(dict.fromkeys([*(cur.get("external_refs") or []), *ext_refs]))
            cur["phase"] = cur.get("phase") or "selected"
            cur["visibility"] = (
                "private"
                if store_model.matches_project(cur, store_model.PERSONAL_SPACE, allow_unscoped=False)
                else "shared"
            )
            if cur["status"] != target_status:
                transition(cur, target_status, a.by, reason=f"started ({target_status})")
            else:
                cur["updated_at"] = now()
            return {}

        self.mutate(item["_id"], fn)
        if workdir:
            workdir.mkdir(parents=True, exist_ok=True)
        final_rec = self.data.get(item["_id"])
        final_ident = {**numbers(final_rec), "id": final_rec["id"], "alias": final_rec["alias"]}
        out = {
            **final_ident,
            "status": final_rec["data"]["status"],
            "visibility": final_rec["data"].get("visibility", "shared"),
            "phase": final_rec["data"].get("phase", "selected"),
            "type": final_rec["data"].get("type", item["type"]),
            "workdir": str(workdir) if workdir else final_rec["data"].get("workdir"),
        }
        if final_rec["data"].get("parent"):
            out["parent"] = final_rec["data"]["parent"]
        out["work_item"] = dict(out)
        out.update(self._prep_start_info(item))
        return out

    @staticmethod
    def _prep_detail_file(prep: dict):
        """The prep details file on this host (a Path inside the state root), or None when absent here."""
        path = prep.get("path")
        if not (isinstance(path, str) and path.startswith(PREP_PATH_PREFIX)):
            return None
        try:
            import config as cfg_mod  # noqa: PLC0415 - only callers that show details need the state root
            root = cfg_mod.state_root()
        except Exception:  # noqa: BLE001 - an unresolved state root just means no details here
            return None
        if root is None:
            return None
        candidate = (Path(root).expanduser() / path).resolve()
        inside = Path(root).expanduser().resolve() in candidate.parents
        return candidate if inside and candidate.is_file() else None

    @staticmethod
    def _prep_start_info(item: dict) -> dict:
        """`prep_state` and `prep_path` for `start`. Details exist only on the host that wrote them;
        the prep itself is never copied into the (shared) iteration."""
        info = {"prep_state": prep_state(item), "prep_path": None}
        prep = item.get("prep")
        if not isinstance(prep, dict):
            return info
        host = prep.get("host")
        found = WorkItems._prep_detail_file(prep)
        if found:
            info["prep_path"] = str(found)
        else:
            info["prep_note"] = (f"prep details are not on this host (written on {host or 'another host'}); "
                                 "rerun the intake processor locally to regenerate them")
        return info

    def attach_report(self, ref: str, *, source: str, report_ref: str,
                      input_id: str | None = None, requester: str | None = None,
                      display_name: str | None = None, channel_origin=None,
                      received_at: str | None = None, note: str | None = None,
                      attachments: list[Any] | None = None, links: list[str] | None = None,
                      by: str = "agent") -> dict:
        """Attach an N:1 user report onto the item's private `feedback` sidecar (idempotent)."""
        if source not in sources():
            raise WorkItemError(f"unknown source {source!r}; known: {', '.join(sources())}", "usage")
        if not isinstance(report_ref, str) or not report_ref.strip():
            raise WorkItemError("--ref must be non-empty", "usage")
        report_ref = report_ref.strip()
        raw_origin = parse_json_arg(channel_origin, "--channel-origin")
        try:
            origin = inputs_mod.validate_channel_origin(raw_origin) if raw_origin is not None else None
        except inputs_mod.InputLedgerError as exc:
            raise WorkItemError(str(exc), "usage") from exc
        recv = iso_time(received_at, "--received-at") if received_at else None
        raw_links = [x.strip() for x in (links or []) if isinstance(x, str) and x.strip()]
        raw_attachments = list(attachments or [])
        local_att_paths, dict_att_entries = self._validate_attachments_input(raw_attachments)
        if local_att_paths and self._state_root() is None:
            raise WorkItemError("cannot store local attachments without state_root", "usage")

        def fn(item):
            if item["status"] not in (*OPEN_STATES, "in_progress", "verifying"):
                raise WorkItemError(
                    f"{label(ident(item))} is {item['status']}; cannot attach report to closed item",
                    "state",
                )
            extra_changed = False
            if raw_links:
                cur_links = list(item.get("links") or [])
                for url in raw_links:
                    if url not in cur_links:
                        cur_links.append(url)
                        extra_changed = True
                item["links"] = cur_links
            if raw_attachments:
                ingested_atts = self._ingest_attachments(
                    item.get("_alias") or item["_id"],
                    local_att_paths,
                    dict_att_entries,
                    origin=f"report:{source}:{report_ref}",
                )
                if ingested_atts:
                    cur_atts = list(item.get("attachments") or [])
                    merged_atts = media_mod.merge_attachments(cur_atts, ingested_atts)
                    if merged_atts != cur_atts:
                        item["attachments"] = merged_atts
                        extra_changed = True

            reports = item.setdefault("reports", [])
            for existing in reports:
                if (existing.get("source") == source and existing.get("ref") == report_ref) or (
                    input_id and existing.get("input_id") == input_id
                ):
                    if extra_changed:
                        item["updated_at"] = now()
                    return {
                        **ident(item),
                        "report_id": existing.get("report_id"),
                        "report_count": len(reports),
                        "duplicate_report": True,
                        **({"_unchanged": True} if not extra_changed else {}),
                    }
            ts = now()
            rid = "rep-" + hashlib.sha256(f"{item['_id']}\0{source}\0{report_ref}".encode()).hexdigest()[:10]
            rep = {
                "report_id": rid,
                "input_id": input_id,
                "source": source,
                "ref": report_ref,
                "requester": requester,
                "display_name": display_name,
                "channel_origin": origin,
                "received_at": recv or ts,
                "note": note,
                "attached_at": ts,
                "attached_by": by,
            }
            reports.append({k: v for k, v in rep.items() if v is not None})
            if input_id:
                iids = item.setdefault("input_ids", [])
                if input_id not in iids:
                    iids.append(input_id)
            item["updated_at"] = ts
            item["history"].append({
                "at": ts, "by": by, "event": "report_attached",
                "report_id": rid, "source": source, "ref": report_ref,
            })
            return {**ident(item), "report_id": rid, "report_count": len(reports), "duplicate_report": False}

        out = self.mutate(ref, fn)
        out.pop("_unchanged", None)
        return out

    def media_list(self, ref: str) -> dict:
        """Return all stored attachments (with `exists_locally`) and `links` for `ref`."""
        item, _ = self.load(ref)
        item_ref = item.get("_alias") or item["_id"]
        sr = self._state_root()
        att_dir = str(media_mod.attachments_dir_for(sr, item_ref)) if sr is not None else None
        out_atts: list[dict] = []
        for entry in media_mod.strip_uncontained_paths(sr, item_ref, item.get("attachments") or []):
            exists = media_mod.is_contained_attachment_path(sr, item_ref, entry.get("local_path"))
            out_atts.append({**entry, "exists_locally": exists})
        return {
            **ident(item),
            "links": list(item.get("links") or []),
            "attachments_dir": att_dir,
            "attachments": out_atts,
        }

    def media_attach(
        self,
        ref: str,
        files: list[str],
        *,
        role: str = "input",
        alt: str | None = None,
        origin: str = "local",
    ) -> dict:
        """Validate and attach local image/video files to `ref` with role (`input` | `verification`)."""
        sr = self._state_root()
        if sr is None:
            raise WorkItemError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
        norm_role = (role or "input").strip().lower()
        if norm_role not in media_mod.ATTACHMENT_ROLES:
            raise WorkItemError(
                f"attachment role must be one of {', '.join(media_mod.ATTACHMENT_ROLES)}, got {role!r}",
                "usage",
            )
        if not files:
            raise WorkItemError("at least one --file is required", "usage")
        item, _ = self.load(ref)
        item_ref = item.get("_alias") or item["_id"]
        if norm_role == "verification":
            # Fail closed: never allow attaching a file whose sha256 matches an existing input
            # (or legacy role-less) attachment as role="verification".
            import hashlib  # noqa: PLC0415

            existing_input_shas = {
                str(a.get("sha256")).strip().lower()
                for a in (item.get("attachments") or [])
                if isinstance(a, dict)
                and (str(a.get("role") or "").strip().lower() or "input") != "verification"
                and isinstance(a.get("sha256"), str)
                and a.get("sha256").strip()
            }
            for raw_file in files:
                fpath = media_mod.validate_local_attachment(raw_file)
                digest = hashlib.sha256(media_mod._read_regular_file_limited(fpath)).hexdigest().lower()
                if digest in existing_input_shas:
                    raise media_mod.MediaError(
                        f"{fpath.name}: matches existing input attachment sha256; refusing role='verification'",
                        "invalid",
                    )
        ingested = media_mod.ingest_local_attachments(
            sr, item_ref, files, origin=origin, role=norm_role, alt=alt,
        )

        def _save(cur):
            cur_raw = list(cur.get("attachments") or [])
            cur_clean = media_mod.strip_uncontained_paths(sr, item_ref, cur_raw)
            if norm_role == "verification":
                cur_input_shas = {
                    str(a.get("sha256")).strip().lower()
                    for a in cur_clean
                    if isinstance(a, dict)
                    and (str(a.get("role") or "").strip().lower() or "input") != "verification"
                    and isinstance(a.get("sha256"), str)
                    and a.get("sha256").strip()
                }
                for rec in ingested:
                    if str(rec.get("sha256") or "").strip().lower() in cur_input_shas:
                        raise media_mod.MediaError(
                            f"{rec.get('name')}: matches existing input attachment sha256; refusing role='verification'",
                            "invalid",
                        )
            merged = media_mod.merge_attachments(cur_clean, ingested)
            cur["attachments"] = merged
            cur["updated_at"] = now()
            return {"attachments": merged, "added": ingested}

        res = self.mutate(ref, _save)
        return {
            **ident(item),
            "attachments_dir": str(media_mod.attachments_dir_for(sr, item_ref)),
            "added": res.get("added") if isinstance(res, dict) else ingested,
            "attachments": res.get("attachments") if isinstance(res, dict) else ingested,
        }

    def media_fetch(self, ref: str, *, timeout: int = 30) -> dict:
        """Materialize all local & remote attachments for `ref` into `<state-root>/attachments/<ref>/`."""
        sr = self._state_root()
        if sr is None:
            raise WorkItemError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
        item, _ = self.load(ref)
        item_ref = item.get("_alias") or item["_id"]
        att_dir = media_mod.ensure_attachments_dir(sr, item_ref)
        fetched, warnings = media_mod.materialize_for_item(sr, item_ref, item, timeout=timeout)
        fetched = media_mod.strip_uncontained_paths(sr, item_ref, fetched)
        def _save_att(cur):
            cur_raw = list(cur.get("attachments") or [])
            cur_clean = media_mod.strip_uncontained_paths(sr, item_ref, cur_raw)
            merged = media_mod.merge_attachments(cur_clean, fetched)
            if merged == cur_raw:
                return {"_unchanged": True, "attachments": merged}
            cur["attachments"] = merged
            cur["updated_at"] = now()
            return {"changed": True, "attachments": merged}

        res = self.mutate(ref, _save_att)
        changed = bool(isinstance(res, dict) and res.get("changed"))
        final_atts = res.get("attachments") if isinstance(res, dict) and isinstance(res.get("attachments"), list) else fetched
        out_atts = []
        for entry in final_atts:
            exists = media_mod.is_contained_attachment_path(sr, item_ref, entry.get("local_path"))
            out_atts.append({**entry, "exists_locally": exists})
        return {
            **ident(item),
            "links": list(item.get("links") or []),
            "attachments_dir": str(att_dir),
            "attachments": out_atts,
            "warnings": warnings,
            "_persisted": changed,
        }

    # -- prep (the intake processor's stored result)
    @staticmethod
    def _prep_input(raw) -> dict:
        """Parse and validate the processor's JSON; server-set keys are dropped."""
        if isinstance(raw, str) and raw.strip() == "-":
            raw = sys.stdin.read()
        data = parse_json_arg(raw, "--data")
        if not isinstance(data, dict):
            raise WorkItemError("--data must be a JSON object", "usage")
        unknown = sorted(set(data) - set(PREP_KEYS) - set(PREP_SERVER_KEYS))
        if unknown:
            raise WorkItemError(f"unknown prep keys: {', '.join(unknown)}; allowed: {', '.join(PREP_KEYS)}", "usage")
        data = {k: v for k, v in data.items() if k not in PREP_SERVER_KEYS}
        if data.get("type") not in PREP_TYPES:
            raise WorkItemError(f"prep type must be one of: {', '.join(PREP_TYPES)}", "usage")
        summary = data.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            raise WorkItemError("prep summary must be a non-empty string", "usage")
        if len(summary) > PREP_SUMMARY_MAX:
            raise WorkItemError(f"prep summary is {len(summary)} characters; the limit is {PREP_SUMMARY_MAX}", "usage")
        if data.get("confidence") is not None and data["confidence"] not in PREP_CONFIDENCE:
            raise WorkItemError(f"prep confidence must be one of: {', '.join(PREP_CONFIDENCE)}", "usage")
        if data.get("path") is not None:
            path = data["path"]
            if not (isinstance(path, str) and path.startswith(PREP_PATH_PREFIX)
                    and ".." not in Path(path).parts and not Path(path).is_absolute()):
                raise WorkItemError(f"prep path must be relative to the state root, under {PREP_PATH_PREFIX}"
                                    "<ref>/ (for example research/work-items/<ref>/prep.md)", "usage")
        commits = data.get("commits")
        if commits is not None and not (isinstance(commits, dict) and all(
                isinstance(k, str) and isinstance(v, str) for k, v in commits.items())):
            raise WorkItemError("prep commits must be an object of repo -> commit string", "usage")
        questions = data.get("questions")
        if questions is not None:
            if not (isinstance(questions, list) and all(isinstance(x, str) and x.strip() for x in questions)):
                raise WorkItemError("prep questions must be a list of non-empty strings", "usage")
            if len(questions) > PREP_QUESTIONS_MAX:
                raise WorkItemError(f"prep has {len(questions)} questions; the limit is {PREP_QUESTIONS_MAX}", "usage")
            long_q = [i + 1 for i, x in enumerate(questions) if len(x) > PREP_QUESTION_CHARS]
            if long_q:
                raise WorkItemError(f"prep question(s) {long_q} exceed {PREP_QUESTION_CHARS} characters", "usage")
            if not questions:
                data.pop("questions")
        repos = data.get("repos")
        if repos is not None:
            if not (isinstance(repos, list) and all(isinstance(x, str) and x.strip() for x in repos)):
                raise WorkItemError("prep repos must be a list of non-empty strings", "usage")
            cleaned_repos = list(dict.fromkeys(x.strip() for x in repos))
            if cleaned_repos:
                data["repos"] = cleaned_repos
            else:
                data.pop("repos")
        branch = data.get("branch")
        if branch is not None:
            if not isinstance(branch, str) or not is_safe_branch_name(branch.strip()):
                raise WorkItemError("prep branch must be a safe non-empty git branch name", "usage")
            data["branch"] = branch.strip()
        if "already_implemented" in data and data["already_implemented"] is not None:
            if not isinstance(data["already_implemented"], bool):
                raise WorkItemError("prep already_implemented must be a boolean", "usage")
        if "already_implemented_evidence" in data and data["already_implemented_evidence"] is not None:
            ev = data["already_implemented_evidence"]
            if not isinstance(ev, str) or not ev.strip():
                data.pop("already_implemented_evidence", None)
            else:
                data["already_implemented_evidence"] = ev.strip()[:500]
        if "decision_superseded" in data and data["decision_superseded"] is not None:
            raw_ds = data["decision_superseded"]
            if not isinstance(raw_ds, list):
                raise WorkItemError("prep decision_superseded must be a list", "usage")
            cleaned_ds: list[dict] = []
            for entry in raw_ds[:10]:
                if isinstance(entry, str) and entry.strip():
                    cleaned_ds.append({"old_decision": entry.strip()[:120], "new_decision": "", "reason": ""})
                elif isinstance(entry, dict) and str(entry.get("old_decision") or "").strip():
                    cleaned_ds.append({
                        "old_decision": str(entry.get("old_decision") or "").strip()[:120],
                        "new_decision": str(entry.get("new_decision") or "").strip()[:120],
                        "reason": str(entry.get("reason") or "").strip()[:300],
                    })
            if cleaned_ds:
                data["decision_superseded"] = cleaned_ds
            else:
                data.pop("decision_superseded", None)
        digest = data.get("digest")
        if digest is not None:
            if not isinstance(digest, dict):
                raise WorkItemError("prep digest must be an object", "usage")
            unknown = sorted(set(digest) - set(DIGEST_KEYS))
            if unknown:
                raise WorkItemError(f"unknown digest keys: {', '.join(unknown)}; allowed: {', '.join(DIGEST_KEYS)}",
                                  "usage")
            for key in ("group", "reason", "duplicate_of", "attach_to", "parent"):
                if digest.get(key) is not None and not (isinstance(digest[key], str) and digest[key].strip()):
                    raise WorkItemError(f"digest {key} must be a non-empty string", "usage")
            for key in DIGEST_REF_LISTS:
                value = digest.get(key)
                if value is not None and not (isinstance(value, list) and all(
                        isinstance(r, str) and r.strip() for r in value)):
                    raise WorkItemError(f"digest {key} must be a list of references", "usage")
            for key, allowed in (("type", TYPES), ("kind", TYPES), ("priority", PRIORITIES), ("decision", tuple(DECISIONS))):
                if digest.get(key) is not None and digest[key] not in allowed:
                    raise WorkItemError(f"digest {key} must be one of: {', '.join(allowed)}", "usage")
        return data

    def _check_parent_cycle(self, child_id: str, parent_id: str) -> None:
        """Raise WorkItemError('invalid') if setting `child_id.parent = parent_id` introduces a cycle."""
        seen: set[str] = {child_id}
        cur: str | None = parent_id
        while cur:
            if cur in seen:
                raise WorkItemError(f"parent cycle detected involving {cur}", "invalid")
            seen.add(cur)
            try:
                rec = self.data.get(cur)
            except DataError:
                break
            if rec.get("kind") != "work_item":
                break
            cur = (rec.get("data") or {}).get("parent")

    def _check_digest_refs(self, digest: dict, src_id: str) -> None:
        """Every reference must resolve to an existing record; relations follow the rules of `link`."""
        resolved_pre: dict[str, set[str]] = {"blocks_release": set(), "warns_release": set()}
        for rel in DIGEST_REF_LISTS:
            for ref in digest.get(rel) or []:
                target = self._validate_target(rel, ref, src_id=src_id)
                if rel in resolved_pre:
                    resolved_pre[rel].add(target["id"])
        if resolved_pre["blocks_release"] & resolved_pre["warns_release"]:
            raise WorkItemError("digest cannot link the same work_item as both blocks_release and warns_release",
                                "usage")
        for key in ("duplicate_of", "attach_to", "parent"):
            ref = digest.get(key)
            if not ref:
                continue
            target = self.data.get(ref)
            if target["id"] == src_id:
                raise WorkItemError(f"digest {key} cannot be the item itself", "usage")
            if key in ("attach_to", "parent") and target["kind"] != "work_item":
                raise WorkItemError(f"digest {key} {ref!r} is a {target['kind']}; it must be a work_item",
                                    "usage")
            if key == "parent":
                self._check_parent_cycle(src_id, target["id"])

    def prep_record(self, a) -> dict:
        """Store the processor's result in the private `feedback` sidecar `prep`, and backfill empty `repos`/`branch`."""
        data = self._prep_input(getattr(a, "data", None))
        by = (getattr(a, "by", None) or "").strip()
        if not by:
            raise WorkItemError("prep-record needs --by", "usage")
        digest = data.get("digest")
        if digest:
            src, _ = self.load(a.id)
            self._check_digest_refs(digest, src["_id"])

        def fn(item):
            if item["status"] not in PREP_STATES:
                raise WorkItemError(f"{label(ident(item))} is {item['status']}; prep applies only to intake, "
                                    "needs_info or ready items", "state")
            if item["status"] == "ready" and digest and (digest.get("decision") or digest.get("priority")):
                raise WorkItemError("a ready item is already decided: digest decision and priority must be empty",
                                    "usage")
            ts = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            pre_basis = fingerprint(item)
            hist_entry: dict[str, object] = {"at": ts, "by": by, "event": "prep_recorded"}
            backfilled = False
            if data.get("repos") and not item.get("repos"):
                dedup_repos = list(dict.fromkeys(data["repos"]))
                try:
                    cand_stage = store_model.derive_stage("work_item", {**item, "repos": dedup_repos})
                except store_model.ModelError:
                    cand_stage = None
                else:
                    item["repos"] = dedup_repos
                    hist_entry["repos"] = dedup_repos
                    if cand_stage is not None:
                        item.pop("stage", None)
                    backfilled = True
            if data.get("branch") and not item.get("branch"):
                try:
                    cand_stage = store_model.derive_stage("work_item", {**item, "branch": data["branch"]})
                except store_model.ModelError:
                    cand_stage = None
                else:
                    item["branch"] = data["branch"]
                    hist_entry["branch"] = data["branch"]
                    if cand_stage is not None:
                        item.pop("stage", None)
                    backfilled = True
            if backfilled:
                item["updated_at"] = ts
            prep = {k: v for k, v in data.items() if v is not None}
            prep.update(at=ts, by=by, host=socket.gethostname(), basis=fingerprint(item))
            item["prep"] = prep
            item["history"].append(hist_entry)
            return {**ident(item), "status": item["status"], "prep_state": "fresh",
                    "pre_basis": pre_basis, "prep": prep}

        return self.mutate(a.id, fn)

    def mark_pushed(self, ref: str, *, by: str, hitl_id: str, now_dt: dt.datetime | None = None) -> bool:
        """Record `prep.pushed` = {at, hitl_id, basis} when the prep is still fresh; False when it is not."""
        ts = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
        ts = ts.isoformat(timespec="seconds").replace("+00:00", "Z")

        def fn(item):
            if prep_state(item) != "fresh":
                return {"_unchanged": True, "marked": False}
            prep = item["prep"]
            prep["pushed"] = {"at": ts, "hitl_id": hitl_id, "basis": prep["basis"]}
            item["history"].append({"at": ts, "by": by, "event": "prep_pushed", "hitl_id": hitl_id})
            return {"marked": True}

        res = self.mutate(ref, fn)
        return bool(res and res.get("marked"))

    def prep_apply(self, a) -> dict:
        """Carry out the stored suggestion (and the owner's overrides) with the existing commands.

        Needs a fresh `prep`. Links, kind correction, attach-report and the decision go through
        `link`, `edit`, `attach_report` and `decide`, so their rules still apply; links already
        present are no-ops, so a rerun after a refused decision repeats nothing.
        """
        by = (getattr(a, "by", None) or "").strip()
        if not by:
            raise WorkItemError("prep-apply needs --by", "usage")
        rec = self.data.get(a.id)
        if rec["kind"] != "work_item":
            raise WorkItemError(f"{a.id} is a {rec['kind']}, not a work_item")
        fb = load_feedback_for(self.data, rec)
        item, _ = normalize(rec, fb.get("data") if fb else None)
        state = prep_state(item)
        if state != "fresh":
            raise WorkItemError(f"{label(ident(item))} has a {state} prep; process the item again before applying it",
                                "stale", {"prep_state": state})
        expect = getattr(a, "expect_basis", None)
        expect_hash = getattr(a, "expect_prep_hash", None)
        if ((expect is not None and item["prep"].get("basis") != expect)
                or (expect_hash is not None and prep_hash(item["prep"]) != expect_hash)):
            raise WorkItemError(f"{label(ident(item))} was processed again since it was put to the owner; "
                                "the answer no longer matches its prep", "stale", {"prep_state": "changed"})
        digest = item["prep"].get("digest") or {}
        explicit = getattr(a, "decision", None)
        priority = getattr(a, "priority", None)
        applied: list[str] = []
        skipped = None

        decision = explicit or digest.get("decision")
        target = digest.get("attach_to") or digest.get("duplicate_of")
        if not explicit and target:
            decision = "duplicate"
        reason = getattr(a, "reason", None) or (
            digest.get("reason") if decision == digest.get("decision") or (decision == "duplicate" and target)
            else None)
        if item["status"] == "ready" and not explicit:
            decision = None
            skipped = "decision skipped: already ready"
        elif decision is None:
            skipped = "decision skipped: the suggestion has none"
        links = [(rel, ref) for rel in DIGEST_REF_LISTS for ref in digest.get(rel) or []]
        parent_ref = digest.get("parent")
        parent_rec = None
        if parent_ref and not item.get("parent"):
            parent_rec = self.data.get(parent_ref)
            if parent_rec["kind"] != "work_item":
                raise WorkItemError(f"digest parent {parent_ref!r} is a {parent_rec['kind']}; it must be a work_item",
                                    "usage")
            if parent_rec["id"] == item["_id"]:
                raise WorkItemError("digest parent cannot be the item itself", "usage")
            self._check_parent_cycle(item["_id"], parent_rec["id"])
            parent_vis = (parent_rec.get("data") or {}).get("visibility") or "private"
            if (item.get("visibility") or "private") == "shared" and parent_vis != "shared":
                parent_rec = None
        wtype = digest.get("type") or digest.get("kind")
        type_change = bool(wtype and wtype != item.get("type"))
        duplicate_of = waiting_on = None

        # Validate everything first: nothing is written unless every step can succeed.
        if decision is not None:
            closed = self._kept_item(item, digest)[1] if decision == "duplicate" else False
            check_decision(item, decision, kind=wtype, target=bool(target), target_closed=closed)
            if decision == "accept":
                priority = priority or digest.get("priority") or _decided_priority(item)
            for missing in missing_inputs(decision, priority, reason, asked=bool(open_questions(item))):
                raise WorkItemError(f"{decision} needs a {missing} (--{missing} or the suggestion's {missing})", "usage")
            if decision == "needs_info":
                waiting_on = who_to_ask(item)
            if decision == "duplicate":
                if self.data.get(target)["id"] == item["_id"]:
                    raise WorkItemError("a work_item cannot duplicate itself", "usage")
                duplicate_of = target
        for rel, ref in links:
            linked = self._validate_target(rel, ref, src_id=item["_id"])
            if rel == "depends_on" and linked["kind"] == "work_item" and self._has_dep_path(linked["id"], item["_id"]):
                raise WorkItemError(f"dependency cycle: {label(linked)} already depends on {label(ident(item))}",
                                    "invalid")
            if rel == "blocks_release":
                self._check_no_release_self_deadlock(item, rec, linked)
        if type_change and item["status"] not in EDITABLE:
            raise WorkItemError(f"{label(ident(item))} is {item['status']}; its type cannot be corrected", "state")

        if getattr(a, "dry_run", False):
            plan = [f"link {rel} {ref}" for rel, ref in links]
            if parent_rec is not None:
                plan.append(f"parent {label(parent_rec)}")
            if decision is not None:
                if decision == "duplicate" and digest.get("attach_to") and item.get("ref"):
                    plan.append(f"attach-report {digest['attach_to']}")
                plan.append(f"decision {decision}" + (f" {priority}" if priority else ""))
            if type_change:
                plan.append(f"type {wtype}")
            if skipped:
                plan.append(skipped)
            return {**ident(item), "status": item["status"], "applied": plan, "dry_run": True,
                    "effective": {"decision": decision, "priority": priority, "reason": reason}}

        for rel, ref in links:
            res = self.link(SimpleNamespace(id=item["_id"], rel=rel, target=ref))
            if res["changed"]:
                applied.append(f"link {rel} {ref}")
        if parent_rec is not None:
            _pid = parent_rec["id"]
            _pref = label(parent_rec)

            def _set_parent(cur: dict):
                if cur.get("parent"):
                    return {"_unchanged": True}
                cur["parent"] = _pid
                return {"parent": _pid}

            p_res = self.mutate(item["_id"], _set_parent)
            if p_res and not p_res.get("_unchanged"):
                applied.append(f"parent {_pref}")
        if decision is not None:
            if decision == "duplicate" and digest.get("attach_to") and item.get("ref"):
                self.attach_report(
                    digest["attach_to"], source=item["source"], report_ref=item["ref"],
                    requester=item.get("requester"), channel_origin=item.get("channel_origin"),
                    received_at=item.get("received_at"), by=by)
                applied.append(f"attach-report {digest['attach_to']}")
            self.decide(SimpleNamespace(
                id=item["_id"], decision=decision, by=by, priority=priority,
                reason=reason, duplicate_of=duplicate_of, auto_start=False, due=None, revisit_at=None,
                trigger=None, clear_trigger=False, waiting_on=waiting_on, repro=None, fixed_in=None))
            applied.append(f"decision {decision}" + (f" {priority}" if priority else ""))
        if type_change:
            if self.load(item["_id"])[0]["status"] in EDITABLE:
                self.edit(SimpleNamespace(
                    id=item["_id"], by=by, title=None, type=wtype, kind=None, parent=None, repo=None, due=None,
                    assignee=None, trigger=None, clear_trigger=False, note=None, fixed_in=None,
                    source_ref="prep-apply", review=False))
                applied.append(f"type {wtype}")
            else:
                applied.append("type skipped: the item is closed")
        if skipped:
            applied.append(skipped)

        def fn(cur):
            cur["history"].append({"at": now(), "by": by, "event": "prep_applied", "applied": applied})
            return {}
        self.mutate(item["_id"], fn)
        final, _ = self.load(item["_id"])
        return {**ident(final), "status": final["status"], "applied": applied}

    def archive(self, ref: str, *, by: str, reason: str, now_dt: dt.datetime | None = None,
                reason_code: str | None = None) -> dict:
        """Archive an open intake item into `archived` (reversible by newer recurrence)."""
        cleaned_reason = (reason or "").strip()
        if not cleaned_reason:
            raise WorkItemError("archive needs a non-empty --reason", "usage")

        def fn(item):
            if item["status"] not in OPEN_STATES:
                raise WorkItemError(
                    f"{label(ident(item))} is {item['status']}; only open items can be archived",
                    "state",
                )
            transition(item, "archived", by, archived_reason=cleaned_reason, reason=cleaned_reason,
                       **({"reason_code": reason_code} if reason_code else {}))
            if now_dt is not None:
                ts_override = now_dt.astimezone().isoformat(timespec="seconds")
                item["archived_at"] = ts_override
                item["updated_at"] = ts_override
                item["history"][-1]["at"] = ts_override
            return {
                **ident(item),
                "status": "archived",
                "bucket": item.get("bucket"),
                "archived_at": item["archived_at"],
                "archived_reason": cleaned_reason,
                **({"reason_code": reason_code} if reason_code else {}),
            }

        return self.mutate(ref, fn)

    def archive_stale(self, *, bucket: str = "telemetry", days: int | float = 30, by: str = "reconcile",
                      dry_run: bool = False, include_work: bool = False, confirm: bool = False,
                      now_dt: dt.datetime | None = None) -> dict:
        """Archive idle `telemetry` or open `suggestion` items older than `days`. Never archives `work` without include_work+confirm."""
        if (isinstance(days, bool) or not isinstance(days, (int, float))
                or not math.isfinite(days) or days < 0):
            raise WorkItemError("--days must be a finite non-negative number", "usage")
        if bucket not in (*BUCKETS, "all"):
            raise WorkItemError(f"unknown bucket {bucket!r}; expected: {', '.join(BUCKETS)}, all", "usage")
        touches_work = bucket in ("work", "all") or include_work
        if touches_work and not (include_work and confirm):
            raise WorkItemError(
                "archiving work items requires both --include-work and --confirm",
                "confirm_required",
            )
        cur = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
        try:
            cutoff = cur - dt.timedelta(days=days)
        except OverflowError as exc:
            raise WorkItemError("--days is out of range", "usage") from exc
        candidates: list[dict] = []
        for item in self.all():
            if not self._in_own_project(item):
                continue
            ib = item.get("bucket") or DEFAULT_BUCKET
            if bucket != "all" and ib != bucket:
                continue
            if ib == "work" and not (include_work and confirm):
                continue
            allowed_states = ("intake", "needs_info", "deferred") if ib == "suggestion" else ("intake",)
            if item["status"] not in allowed_states:
                continue
            if ib == "suggestion" and item["status"] in ("deferred", "needs_info") and item.get("revisit_at"):
                rev_dt = _parse_iso_dt(item.get("revisit_at"))
                if rev_dt is not None and rev_dt > cur:
                    continue
            last_dt = _last_activity_dt(item)
            if last_dt is not None and last_dt <= cutoff:
                candidates.append(item)

        days_label = int(days) if isinstance(days, float) and days.is_integer() else days
        archived: list[dict] = []
        for item in sorted(candidates, key=sort_key):
            ib = item.get("bucket") or DEFAULT_BUCKET
            reason = f"idle {ib} item for >{days_label}d"
            rc = STALE_SUGGESTION if ib == "suggestion" else None
            if dry_run:
                archived.append({
                    **ident(item),
                    "bucket": item.get("bucket"),
                    "title": item.get("title"),
                    "ref": item.get("ref"),
                    "updated_at": item.get("updated_at"),
                    **({"reason_code": rc} if rc else {}),
                })
            else:
                archived.append(self.archive(item["_id"], by=by, reason=reason, now_dt=now_dt, reason_code=rc))
        return {
            "dry_run": dry_run,
            "bucket": bucket,
            "days": days,
            "count": len(archived),
            "archived": archived,
        }

    def spawn(
        self,
        ref: str,
        *,
        to_space: str,
        title: str | None = None,
        summary: str = "",
        wtype: str | None = None,
        lane: str | None = None,
        priority: str | None = None,
        repos: list[str] | None = None,
        depends_on: bool = True,
        by: str = "agent",
    ) -> dict:
        """Create a sanitized cross-Space work item derived from `ref`.

        Raw business context stays on a private `feedback` (`FB-`) sidecar linked to the
        source work item (synced only to `loome-env`, never copied onto the new Space's
        record). The new item carries `derived_from` pointing to the source item, and
        when `depends_on` is True the source item carries `depends_on` pointing to the
        spawned item.
        """
        target_space = (to_space or "").strip()
        if not target_space:
            raise WorkItemError("--to-space must be a non-empty Space slug", "usage")
        clean_lane = lane.strip() if isinstance(lane, str) and lane.strip() else None
        if priority is not None and priority not in PRIORITIES:
            raise WorkItemError(f"unknown priority {priority!r}; expected: {', '.join(PRIORITIES)}", "usage")
        self.data.ensure()
        src_item, _ = self.load(ref)
        src_id = src_item["_id"]
        src_ref = label(ident(src_item))
        src_space = src_item.get("project")
        norm_type = wtype or src_item.get("type") or DEFAULT_TYPE
        if norm_type not in TYPES:
            raise WorkItemError(f"unknown type {norm_type!r}; expected: {', '.join(TYPES)}", "usage")
        eff_priority = priority or src_item.get("priority")
        if eff_priority is not None and eff_priority not in PRIORITIES:
            raise WorkItemError(f"unknown priority {eff_priority!r}; expected: {', '.join(PRIORITIES)}", "usage")
        aliases = load_actor_aliases(self.rules)
        norm_by = store_model.normalize_actor(by, aliases) or by
        ts = now()
        spawned_ref = f"spawn:{hashlib.sha256(f'{src_id}:{target_space}:{ts}'.encode('utf-8')).hexdigest()[:16]}"
        new_data: dict = {
            "title": (title or "").strip() or f"[{target_space}] Sanitized derived item",
            "summary": (summary or "").strip(),
            "project": target_space,
            "source": "manual",
            "bucket": DEFAULT_BUCKET,
            "ref": spawned_ref,
            "requester": store_model.normalize_actor(src_item.get("requester"), aliases),
            "type": norm_type,
            "repos": list(repos or []),
            "priority": eff_priority,
            "links": [],
            "received_at": ts,
            "created_at": ts,
            "updated_at": ts,
            "status": "intake",
            "visibility": "private",
            "auto_start": False,
            "history": [{
                "at": ts,
                "by": norm_by,
                "state": "intake",
                "reason": f"spawned sanitized into space {target_space}",
            }],
        }
        if clean_lane:
            new_data["lane"] = clean_lane
        added = self.data.add("work_item", new_data)
        new_rec = added["record"] if isinstance(added, dict) and isinstance(added.get("record"), dict) else added
        new_id = new_rec["id"]
        raw_context = {
            "source_work_item": src_id,
            "source_ref": src_ref,
            "source_space": src_space,
            "raw_title": src_item.get("title"),
            "raw_summary": src_item.get("summary"),
            "raw_ref": src_item.get("ref"),
            "raw_links": list(src_item.get("links") or []),
            "spawned_id": new_id,
            "spawned_to_space": target_space,
            "spawned_at": ts,
        }
        existing_fb = load_feedback_for(self.data, src_id)
        existing_rc = (existing_fb.get("data") or {}).get("raw_context") if existing_fb else None
        existing_rcs = list((existing_fb.get("data") or {}).get("raw_contexts") or []) if existing_fb else []
        fb_patch: dict = {"raw_context": raw_context}
        if existing_rc is not None and existing_rc != raw_context:
            if existing_rc not in existing_rcs:
                existing_rcs.append(existing_rc)
            if raw_context not in existing_rcs:
                existing_rcs.append(raw_context)
            fb_patch["raw_contexts"] = existing_rcs
        fb = update_feedback(
            self.data,
            src_id,
            src_item.get("title") or src_ref,
            fb_patch,
        )
        self.data.link(new_id, "derived_from", src_id)
        if depends_on:
            self.data.link(src_id, "depends_on", new_id)
        return {
            "source": ident(src_item),
            "source_space": src_space,
            "feedback_id": fb["id"],
            "spawned": {
                "id": new_id,
                "alias": new_rec["alias"],
                "project": target_space,
                "visibility": new_data["visibility"],
                "type": norm_type,
                **({"lane": new_data["lane"]} if new_data.get("lane") else {}),
                "title": new_data["title"],
                "derived_from": src_id,
                "depends_on_attached": bool(depends_on),
            },
        }

    def add_callback(self, ref: str, callback_spec, *, by: str = "agent") -> dict:
        """Attach or replace a declarative callback on an intake item."""
        parsed = parse_json_arg(callback_spec, "--callback")
        try:
            cb = callbacks_mod.validate_callback(parsed)
        except callbacks_mod.CallbackError as exc:
            raise WorkItemError(str(exc), "usage") from exc

        def fn(item):
            cbs = item.setdefault("callbacks", [])
            replaced = False
            for idx, existing in enumerate(cbs):
                if existing.get("id") == cb["id"]:
                    cbs[idx] = cb
                    replaced = True
                    break
            if not replaced:
                cbs.append(cb)
            ts = now()
            item["updated_at"] = ts
            item["history"].append({
                "at": ts, "by": by, "event": "callback_added", "callback_id": cb["id"],
            })
            return {**ident(item), "callback": cb, "replaced": replaced, "callback_count": len(cbs)}

        return self.mutate(ref, fn)

    def apply_all(self) -> list[dict]:
        if not self.rules:
            raise WorkItemError("apply-rules needs a rules file (config paths.intake_rules or --rules)", "usage")
        changed = []
        for item in self.all():
            if not self._in_own_project(item) or item["status"] != "intake":
                continue

            def fn(cur):
                before = (
                    json.dumps(stored(cur), sort_keys=True, ensure_ascii=False),
                    _sidecar_snapshot(cur),
                )
                rid = apply_rules(cur, self.rules)
                after = (
                    json.dumps(stored(cur), sort_keys=True, ensure_ascii=False),
                    _sidecar_snapshot(cur),
                )
                if after == before:
                    return {"_unchanged": True}
                res = {**ident(cur), "rule": rid, "priority": cur.get("priority"),
                       "status": cur["status"]}
                if cur.get("rule_match"):
                    res["rule_match"] = dict(cur["rule_match"])
                return res
            out = self.mutate(item["_id"], fn)
            if out and (out.get("rule") or out.get("rule_match")):
                changed.append(out)
        return changed

    def collect(
        self,
        *,
        sources: list[str] | str | None = None,
        dry_run: bool = False,
        by: str | None = None,
        loome_root: Path | None = None,
    ) -> dict:
        """Run registered adapter intake collectors for the configured owner and record new items."""
        owner = (self.rules or {}).get("owner")
        if not isinstance(owner, str) or not owner.strip():
            return {
                "owner": None,
                "dry_run": dry_run,
                "sources": [],
                "collected": 0,
                "added": 0,
                "deduped": 0,
                "items": [],
                "skipped": "no_owner",
                "warnings": ["no intake owner configured in intake-rules.json"],
            }
        owner_clean = owner.strip()
        collectors, warnings = discover_collectors(loome_root=loome_root)

        if isinstance(sources, str):
            wanted = [sources.strip()] if sources.strip() else []
        elif isinstance(sources, list):
            wanted = [s.strip() for s in sources if isinstance(s, str) and s.strip()]
        else:
            wanted = []

        if wanted:
            missing = [s for s in wanted if s not in collectors]
            if missing:
                available = ", ".join(sorted(collectors)) or "(none)"
                raise WorkItemError(
                    f"no intake collector registered for source(s): {', '.join(missing)}; available: {available}",
                    "usage",
                )
            selected = [collectors[s] for s in dict.fromkeys(wanted)]
        else:
            selected = list(collectors.values())

        if not selected:
            return {
                "owner": owner_clean,
                "dry_run": dry_run,
                "sources": [],
                "collected": 0,
                "added": 0,
                "deduped": 0,
                "items": [],
                "skipped": "no_collectors",
                "warnings": warnings,
            }

        all_items = [i for i in self.all() if self._in_own_project(i)]
        existing_by_ref = {(i.get("source"), i.get("ref")): i for i in all_items}
        source_summaries: list[dict] = []
        results_items: list[dict] = []
        reconciled_items: list[dict] = []

        for spec in selected:
            src_name = spec["source"]
            src_summary: dict = {"source": src_name, "collected": 0, "added": 0, "deduped": 0, "reconciled": 0}
            open_for_source = [
                {
                    "id": i["_id"],
                    "alias": i.get("_alias"),
                    "ref": i["ref"],
                    "status": i["status"],
                }
                for i in all_items
                if i.get("source") == src_name
                and i.get("status") in ("intake", "ready")
                and isinstance(i.get("ref"), str)
                and i["ref"].strip()
            ]
            try:
                mod = callbacks_mod.load_intake_collector(
                    spec["adapter"], spec["collector"], loome_root=loome_root,
                )
                collect_fn = mod.collect
                accepts_open_items = False
                try:
                    sig = inspect.signature(collect_fn)
                    accepts_open_items = "open_items" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    )
                except (TypeError, ValueError):
                    accepts_open_items = False
                raw_res = collect_fn(owner_clean, open_items=open_for_source) if accepts_open_items else collect_fn(owner_clean)
            except Exception as exc:  # noqa: BLE001 - one failing collector never blocks others
                msg = f"{src_name}: collector failed ({type(exc).__name__}: {exc})"
                warnings.append(msg)
                src_summary["skipped"] = "collector_error"
                src_summary["warning"] = msg
                source_summaries.append(src_summary)
                continue

            if isinstance(raw_res, list):
                raw_items = raw_res
                raw_reconcile = []
                src_skipped = None
                src_warning = None
            elif isinstance(raw_res, dict):
                raw_items = raw_res.get("items") or []
                raw_reconcile = raw_res.get("reconcile") or []
                src_skipped = raw_res.get("skipped")
                src_warning = raw_res.get("warning")
            else:
                msg = f"{src_name}: collector returned unexpected {type(raw_res).__name__}"
                warnings.append(msg)
                src_summary["skipped"] = "invalid_collector_output"
                src_summary["warning"] = msg
                source_summaries.append(src_summary)
                continue

            if src_skipped:
                src_summary["skipped"] = src_skipped
            if isinstance(src_warning, str) and src_warning.strip():
                src_summary["warning"] = src_warning.strip()
                warnings.append(f"{src_name}: {src_warning.strip()}")
            elif src_skipped:
                warnings.append(f"{src_name}: skipped ({src_skipped})")

            for cand in raw_items:
                if not isinstance(cand, dict):
                    continue
                cand_ref = cand.get("ref")
                cand_title = cand.get("title")
                if not isinstance(cand_ref, str) or not cand_ref.strip() or not isinstance(cand_title, str) or not cand_title.strip():
                    continue
                cand_source = cand.get("source") or src_name
                if cand_source != src_name:
                    warnings.append(f"{src_name}: ignored item {cand_ref!r} with mismatched source {cand_source!r}")
                    continue
                cand_ref = cand_ref.strip()
                cand_title = cand_title.strip()
                src_summary["collected"] += 1

                cur = existing_by_ref.get((src_name, cand_ref))
                can_reopen = (
                    cur is not None
                    and cur.get("status") == "archived"
                    and cur.get("reason_code") in REMOTE_RECONCILE_REASON_CODES
                )
                if dry_run:
                    if can_reopen:
                        src_summary["reopened"] = src_summary.get("reopened", 0) + 1
                        action = "reopen"
                    elif cur is not None:
                        src_summary["deduped"] += 1
                        action = "dedupe"
                    else:
                        src_summary["added"] += 1
                        existing_by_ref[(src_name, cand_ref)] = cand
                        action = "add"
                    results_items.append({
                        "source": src_name,
                        "ref": cand_ref,
                        "title": cand_title,
                        "kind": cand.get("kind"),
                        "priority": cand.get("priority"),
                        "action": action,
                    })
                    continue

                if cur is not None:
                    if can_reopen:
                        ts = now()
                        actor = by or f"collector:{src_name}"
                        def _reopen(item: dict, _ts=ts, _actor=actor, _src=src_name) -> dict:
                            if item.get("status") != "archived" or item.get("reason_code") not in REMOTE_RECONCILE_REASON_CODES:
                                return {**ident(item), "status": item["status"], "duplicate_ref": True, "_unchanged": True}
                            item["status"] = "intake"
                            item["auto_start"] = False
                            item["prep_epoch"] = int(item.get("prep_epoch") or 0) + 1
                            item["updated_at"] = _ts
                            for key in ("archived_at", "archived_reason", "decided_at", "reason_code"):
                                item.pop(key, None)
                            item["history"].append({
                                "at": _ts,
                                "by": _actor,
                                "state": "intake",
                                "event": "reopened_from_archive",
                                "from": "archived",
                                "reason": f"reappeared as active in {_src}",
                            })
                            return {**ident(item), "status": "intake", "duplicate_ref": True, "reopened": True}
                        reopen_res = self.mutate(cur["_id"], _reopen)
                        if reopen_res.get("reopened"):
                            src_summary["reopened"] = src_summary.get("reopened", 0) + 1
                            cur["status"] = "intake"
                            cur.pop("reason_code", None)
                        else:
                            src_summary["deduped"] += 1
                        results_items.append({**reopen_res, "source": src_name, "ref": cand_ref})
                        continue
                    src_summary["deduped"] += 1
                    results_items.append({
                        "id": cur["_id"],
                        "alias": cur["_alias"],
                        **cur.get("_numbers", {}),
                        "status": cur["status"],
                        "duplicate_ref": True,
                        "source": src_name,
                        "ref": cand_ref,
                    })
                    continue

                add_args = SimpleNamespace(
                    source=src_name,
                    ref=cand_ref,
                    title=cand_title,
                    summary=cand.get("summary") or "",
                    requester=cand.get("requester"),
                    assignee=cand.get("assignee"),
                    type=cand.get("type") or cand.get("kind") or (None if cand.get("bucket") == "suggestion" else DEFAULT_TYPE),
                    kind=None,
                    parent=cand.get("parent"),
                    visibility=cand.get("visibility"),
                    status=cand.get("status"),
                    repo=cand.get("repos") or [],
                    priority=cand.get("priority"),
                    link=cand.get("links") or [],
                    attachment=cand.get("attachments") or [],
                    received_at=cand.get("received_at"),
                    due=cand.get("due"),
                    trigger=None,
                    derived_from=[],
                    depends_on=[],
                    subject_version=None,
                    bucket=cand.get("bucket"),
                    channel_origin=None,
                    callback=[],
                    input_id=None,
                    by=by or f"collector:{src_name}",
                )
                try:
                    added_res = self.add(add_args)
                except IntakeError as exc:
                    warnings.append(f"{src_name}: skipped item {cand_ref!r} ({exc})")
                    continue
                if added_res.get("duplicate_ref"):
                    src_summary["deduped"] += 1
                else:
                    src_summary["added"] += 1
                existing_by_ref[(src_name, cand_ref)] = {
                    "_id": added_res["id"],
                    "_alias": added_res["alias"],
                    "_numbers": {k: added_res[k] for k in ("number", "full_number") if k in added_res},
                    "status": added_res["status"],
                }
                results_items.append({**added_res, "source": src_name, "ref": cand_ref})

            open_by_ref = {
                str(i["ref"]).strip(): i
                for i in all_items
                if i.get("source") == src_name
                and i.get("status") in ("intake", "ready")
                and isinstance(i.get("ref"), str)
                and i["ref"].strip()
            }
            for rec_cand in raw_reconcile:
                if not isinstance(rec_cand, dict):
                    continue
                if rec_cand.get("action") != "archive":
                    continue
                rec_source = rec_cand.get("source") or src_name
                if rec_source != src_name:
                    warnings.append(f"{src_name}: ignored reconcile entry with mismatched source {rec_source!r}")
                    continue
                rec_ref = str(rec_cand.get("ref") or "").strip()
                target_item = open_by_ref.get(rec_ref)
                if target_item is None:
                    continue
                reason_code = str(rec_cand.get("reason_code") or "").strip() or "remote_closed"
                reason = str(rec_cand.get("reason") or "").strip() or f"reconciled from {src_name}"
                if dry_run:
                    src_summary["reconciled"] += 1
                    reconciled_items.append({
                        "id": target_item["_id"],
                        "alias": target_item.get("_alias"),
                        "source": src_name,
                        "ref": rec_ref,
                        "status": target_item["status"],
                        "action": "archive",
                        "reason_code": reason_code,
                        "reason": reason,
                    })
                    continue
                try:
                    arch_res = self.archive(
                        target_item["_id"],
                        by=by or f"collector:{src_name}",
                        reason=reason,
                        reason_code=reason_code,
                    )
                except WorkItemError as exc:
                    warnings.append(f"{src_name}: reconcile skipped {rec_ref!r} ({exc})")
                    continue
                src_summary["reconciled"] += 1
                reconciled_items.append({
                    **arch_res,
                    "source": src_name,
                    "ref": rec_ref,
                    "action": "archive",
                })

            source_summaries.append(src_summary)

        return {
            "owner": owner_clean,
            "dry_run": dry_run,
            "sources": source_summaries,
            "collected": sum(s["collected"] for s in source_summaries),
            "added": sum(s["added"] for s in source_summaries),
            "deduped": sum(s["deduped"] for s in source_summaries),
            "reconciled": sum(s["reconciled"] for s in source_summaries),
            "reopened": sum(s.get("reopened", 0) for s in source_summaries),
            "items": results_items,
            **({"reconciled_items": reconciled_items} if reconciled_items else {}),
            "warnings": warnings,
        }
