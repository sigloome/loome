#!/usr/bin/env python3
"""Hard-cut migration tool for loome Scheme B unified Work Item tree (D-94bb5020 / IT-9e58ee79).

Migrates a legacy loome SQLite store (`intake`, `iteration`, `task`, `led_to`) into the unified
Scheme B store (`work_item` tree + private `feedback` sidecars + `sources` links), optionally
migrates auxiliary `<state-root>` files and emits `--user` / `--project` JSONL exports, and
verifies all post-migration invariants before any atomic replacement.

Tool-agnostic; Python standard library only.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import model  # noqa: E402
import ops  # noqa: E402

MIGRATION_NAMESPACE = uuid.UUID("c4a9e3b2-1f6d-4e8a-9b5c-7d2e4f1a8c3b")

LEGACY_KINDS = frozenset(("intake", "iteration", "task"))
LEGACY_PREFIXES = frozenset(("in", "it", "task", "tsk"))
ALL_ID_PREFIXES = frozenset(model.PREFIX_KIND) | LEGACY_PREFIXES

PRIVATE_ONLY_FIELDS = frozenset(model.PRIVATE_ONLY_WORK_ITEM_FIELDS)
RAW_INTAKE_PROVENANCE_FIELDS = ("summary", "requester", "links", "source", "ref", "history")
SAFE_COARSE_SOURCES = frozenset(("manual", "gitlab", "tapd", "bot", "chat", "telemetry"))
PRIVATE_CHANNEL_SOURCES = frozenset(("chat", "bot"))

INTAKE_STATUS_MAP = {
    "new": "intake",
    "intake": "intake",
    "needs_info": "needs_info",
    "deferred": "deferred",
    "accepted": "ready",
    "ready": "ready",
    "linked": "in_progress",
    "in_progress": "in_progress",
    "verifying": "verifying",
    "released": "released",
    "done": "done",
    "declined": "declined",
    "duplicate": "duplicate",
    "cancelled": "cancelled",
    "archived": "archived",
}

ITERATION_STATUS_MAP = {
    "draft": "ready",
    "ready": "ready",
    "in_progress": "in_progress",
    "verifying": "verifying",
    "released": "released",
    "done": "done",
    "cancelled": "cancelled",
    "archived": "archived",
    "deferred": "deferred",
    "needs_info": "needs_info",
    "declined": "declined",
    "duplicate": "duplicate",
    "intake": "intake",
}

TASK_STATUS_MAP = {
    "draft": "ready",
    "ready": "ready",
    "in_progress": "in_progress",
    "verifying": "verifying",
    "released": "released",
    "done": "done",
    "cancelled": "cancelled",
    "archived": "archived",
    "deferred": "deferred",
    "needs_info": "needs_info",
    "declined": "declined",
    "duplicate": "duplicate",
    "intake": "intake",
}

WORK_ITEM_TYPE_MAP = {
    "epic": "epic",
    "feature": "feature",
    "bug": "bug",
    "improvement": "improvement",
    "chore": "chore",
    "task": "task",
    "fix": "bug",
    "defect": "bug",
    "enhancement": "improvement",
    "refactor": "improvement",
    "story": "feature",
    "requirement": "feature",
}

INTAKE_SCHEDULING_FIELDS = (
    "priority",
    "auto_start",
    "due",
    "trigger",
    "triggers",
    "revisit_at",
    "repro",
    "repro_released",
    "bucket",
    "waiting_on",
    "reason",
    "reason_code",
    "input_ids",
    "received_at",
    "decided_at",
    "done_at",
    "result",
    "archived_at",
    "archived_reason",
    "pre_release_mode_confirmed",
    "pre_release_mode_source",
    "pre_release_mode_reason",
    "pre_release_modes",
    "fixed_in",
    "fixed_in_at",
    "merged",
    "seen",
    "seen_versions",
    "subject_version",
    "updated_at",
    "created_at",
    "duplicate_of",
    "regressed_from",
)

INTAKE_SHARED_ALLOWED_EXTRAS = (
    "project",
    "projects",
    "repos",
    "scopes",
    "topics",
    "stage",
    "phase",
    "workdir",
    "acceptance",
    "scope",
    "sources_of_truth",
    "designs",
    "release",
    "review_gate",
    "external_refs",
    "assignee",
    "branch",
    "import_key",
    "import_hash",
    "import_fields",
    "import_links",
)

SHARED_ELIGIBLE_STATUSES = frozenset((
    "ready",
    "in_progress",
    "verifying",
    "released",
    "done",
    "cancelled",
    "archived",
))


class MigrationError(Exception):
    def __init__(self, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.code = code
        self.extra = extra


def _load_sqlite_adapter():
    path = LOOME_ROOT / "adapters" / "sqlite" / "store" / "backend.py"
    if not path.is_file():
        raise MigrationError("storage", f"sqlite store adapter not found at {path}")
    spec = importlib.util.spec_from_file_location("loome_store_sqlite_migrate", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _is_nonempty(value: Any) -> bool:
    return value not in (None, "", [], {})


def _is_record_id(ref: Any) -> bool:
    if not isinstance(ref, str) or "-" not in ref:
        return False
    prefix, rest = ref.split("-", 1)
    if prefix not in ALL_ID_PREFIXES:
        return False
    try:
        parsed = uuid.UUID(rest)
    except ValueError:
        return False
    return str(parsed) == rest


def _projects_of(data: dict) -> set[str]:
    return {p for p in [data.get("project"), *(data.get("projects") or [])] if isinstance(p, str) and p}


def _is_telemetry_intake(data: dict) -> bool:
    if str(data.get("bucket") or "").lower() == "telemetry":
        return True
    src = data.get("source")
    if isinstance(src, str) and src.lower() == "telemetry":
        return True
    if isinstance(src, dict):
        sv = str(src.get("kind") or src.get("channel") or src.get("type") or "").lower()
        if sv == "telemetry":
            return True
    return False


def _map_type(raw: Any, default: str = model.DEFAULT_WORK_ITEM_TYPE) -> str:
    if isinstance(raw, str):
        mapped = WORK_ITEM_TYPE_MAP.get(raw.strip().lower())
        if mapped:
            return mapped
    return default


def _map_status(raw: Any, table: dict[str, str], default: str) -> str:
    if isinstance(raw, str):
        mapped = table.get(raw.strip().lower())
        if mapped:
            return mapped
    return default


def _dedup_legacy(entries: list[str], exclude: set[str] | None = None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    skip = exclude or set()
    for item in entries:
        if not isinstance(item, str) or not item or item in skip or item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _clean_version_data_no_private(data: dict) -> dict:
    return {k: v for k, v in data.items() if k not in PRIVATE_ONLY_FIELDS and v is not None}


def _rewrite_prep_path(prep: Any, in_rec: dict, wi_id: str) -> Any:
    """Rewrite legacy `research/intake/<old_alias_or_id>/...` prep paths to `research/work-items/<WI-alias>/...`."""
    if not isinstance(prep, dict):
        return prep
    path = prep.get("path")
    if not isinstance(path, str) or not path.startswith("research/intake/"):
        return prep
    new_alias = model.alias_of(wi_id)
    rest = path[len("research/intake/"):]
    seg, sep, tail = rest.partition("/")
    known_old = {
        in_rec["alias"],
        in_rec["id"],
        *(x for x in (in_rec["data"].get("legacy") or []) if isinstance(x, str)),
    }
    if seg in known_old or seg.startswith(("IN-", "in-")):
        new_path = f"research/work-items/{new_alias}" + (f"/{tail}" if sep else "")
    else:
        new_path = f"research/work-items/{new_alias}/{rest}" if rest else f"research/work-items/{new_alias}"
    return {**prep, "path": new_path}


def _build_feedback_sidecar(
    in_rec: dict,
    wi_id: str,
    *,
    force_raw_provenance: bool,
) -> tuple[str, dict, str, str] | None:
    """Extract private-only and raw provenance fields from an intake into a `feedback` record.

    Returns `(fb_id, fb_data, device, at)` or `None` when no feedback sidecar is warranted.
    """
    data = in_rec["data"]
    is_tel = _is_telemetry_intake(data)
    nonempty_private = {k: data[k] for k in PRIVATE_ONLY_FIELDS if _is_nonempty(data.get(k))}
    nonempty_raw = {k: data[k] for k in RAW_INTAKE_PROVENANCE_FIELDS if _is_nonempty(data.get(k))}

    # Raw telemetry intakes with zero private-only fields remain machine-local on the telemetry
    # work_item itself so they do not bloat `--user` exports with hundreds of feedback records.
    if is_tel and not nonempty_private:
        return None
    if not nonempty_private and not (force_raw_provenance and nonempty_raw) and not nonempty_raw:
        return None

    fb_id = model.deterministic_id("feedback", f"migrate:fb:{in_rec['id']}")
    fb_data: dict[str, Any] = {
        "title": data.get("title") or in_rec["alias"],
        "wi_id": wi_id,
        "source_intake_id": in_rec["id"],
        "source_intake_alias": in_rec["alias"],
        "target_work_item": wi_id,
    }
    if data.get("project"):
        fb_data["project"] = data["project"]
    for key in ("received_at", "created_at", "updated_at", "assignee"):
        if _is_nonempty(data.get(key)):
            fb_data[key] = data[key]
    for key, val in nonempty_private.items():
        fb_data[key] = _rewrite_prep_path(val, in_rec, wi_id) if key == "prep" else val
    for key, val in nonempty_raw.items():
        fb_data[key] = val
    clean = model.validate("feedback", fb_data)
    return fb_id, clean, in_rec["device"], in_rec["at"]


def _try_merge_repos(base: dict, extra_repos: Any) -> None:
    """Copy intake repos onto a merged work_item only if valid and stage-compatible."""
    if base.get("repos") or not extra_repos:
        return
    if isinstance(extra_repos, str):
        extra_repos = [extra_repos]
    if not isinstance(extra_repos, list) or not all(isinstance(r, str) and r for r in extra_repos):
        return
    probe = {**base, "repos": list(extra_repos)}
    try:
        derived = model.derive_stage("work_item", probe)
        if base.get("stage") and derived and base["stage"] != derived:
            return
    except model.ModelError:
        return
    base["repos"] = list(extra_repos)


def _merge_1to1(it_rec: dict, in_rec: dict, wi_id: str) -> tuple[dict, tuple[str, dict, str, str] | None]:
    """Merge a 1:1 `intake --led_to--> iteration` pair into one shared `work_item` + `feedback`."""
    it_data = it_rec["data"]
    in_data = in_rec["data"]

    out = _clean_version_data_no_private(it_data)
    # Remove stale legacy pointer list to raw `in-...` IDs (replaced by FB --sources--> WI).
    if isinstance(out.get("sources"), list) and all(
        isinstance(x, str) and x.startswith("in-") for x in out["sources"]
    ):
        out.pop("sources", None)

    out["title"] = it_data.get("title") or in_data.get("title")
    out["status"] = _map_status(it_data.get("status"), ITERATION_STATUS_MAP, "ready")
    out["type"] = _map_type(in_data.get("kind") or it_data.get("work_type") or it_data.get("type"))
    out["visibility"] = "shared"

    for key in INTAKE_SCHEDULING_FIELDS:
        if key not in out and _is_nonempty(in_data.get(key)):
            out[key] = in_data[key]
    if "project" not in out and in_data.get("project"):
        out["project"] = in_data["project"]
    _try_merge_repos(out, in_data.get("repos"))

    # Keep non-private source and external collector ref on the shared work_item so external
    # collector deduplication (`work-item add --source gitlab|tapd --ref ...`) continues working;
    # raw chat/bot refs and private provenance (summary, requester, links, history) stay on FB-.
    raw_src = in_data.get("source")
    src_str = raw_src.strip() if isinstance(raw_src, str) and raw_src.strip() else None
    if "source" not in out and src_str:
        out["source"] = src_str
    raw_ref = in_data.get("ref")
    if (
        "ref" not in out
        and isinstance(raw_ref, str)
        and raw_ref.strip()
        and (src_str is None or src_str.lower() not in PRIVATE_CHANNEL_SOURCES)
    ):
        out["ref"] = raw_ref.strip()

    # Keep user-facing numbers first, followed by IT alias and IN alias (deduplicated).
    it_legacy = list(it_data.get("legacy") or [])
    in_legacy = list(in_data.get("legacy") or [])
    user_nums = [x for x in (*it_legacy, *in_legacy) if x not in (it_rec["alias"], in_rec["alias"])]
    out["legacy"] = _dedup_legacy([*user_nums, it_rec["alias"], in_rec["alias"]])

    clean = model.validate("work_item", out)
    fb = _build_feedback_sidecar(in_rec, wi_id, force_raw_provenance=True)
    return clean, fb


def _convert_standalone_iteration(
    it_rec: dict,
    *,
    wtype: str | None = None,
    parent_id: str | None = None,
    exclude_legacy: set[str] | None = None,
) -> dict:
    it_data = it_rec["data"]
    out = _clean_version_data_no_private(it_data)
    if isinstance(out.get("sources"), list) and all(
        isinstance(x, str) and x.startswith("in-") for x in out["sources"]
    ):
        out.pop("sources", None)
    out["status"] = _map_status(it_data.get("status"), ITERATION_STATUS_MAP, "ready")
    out["type"] = wtype or _map_type(it_data.get("work_type") or it_data.get("type"))
    out["visibility"] = "shared"
    if parent_id:
        out["parent"] = parent_id
    out["legacy"] = _dedup_legacy([*(it_data.get("legacy") or []), it_rec["alias"]], exclude=exclude_legacy)
    return model.validate("work_item", out)


def _convert_intake(
    in_rec: dict,
    wi_id: str,
    *,
    visibility: str,
    parent_id: str | None = None,
) -> tuple[dict, tuple[str, dict, str, str] | None]:
    in_data = in_rec["data"]
    is_tel = _is_telemetry_intake(in_data)
    status = _map_status(in_data.get("status"), INTAKE_STATUS_MAP, "intake")
    wtype = _map_type(in_data.get("kind") or in_data.get("type"))

    out: dict[str, Any] = {
        "title": in_data.get("title") or in_rec["alias"],
        "status": status,
        "type": wtype,
        "visibility": visibility,
    }
    if parent_id:
        out["parent"] = parent_id
    if is_tel:
        out["bucket"] = "telemetry"
        out["visibility"] = "private"

    for key in (*INTAKE_SHARED_ALLOWED_EXTRAS, *INTAKE_SCHEDULING_FIELDS):
        if key not in out and key in in_data and in_data[key] is not None:
            out[key] = in_data[key]

    if out["visibility"] == "private":
        # Keep operational fields (`ref`, `source`, `summary`, `requester`, `links`, `history`) on
        # private work_items matching `work_items.add()`, while keeping PRIVATE_ONLY_FIELDS strictly
        # on the linked `feedback` sidecar so future promotion to `shared` stays DAG-clean.
        for key in RAW_INTAKE_PROVENANCE_FIELDS:
            if key in in_data and in_data[key] is not None:
                out[key] = in_data[key]
    else:
        # Shared work_item: keep non-private source and external collector ref on the work_item so
        # dedup works across machines; raw provenance stays on the private `feedback` sidecar.
        raw_src = in_data.get("source")
        src_str = raw_src.strip() if isinstance(raw_src, str) and raw_src.strip() else None
        if "source" not in out and src_str:
            out["source"] = src_str
        raw_ref = in_data.get("ref")
        if (
            "ref" not in out
            and isinstance(raw_ref, str)
            and raw_ref.strip()
            and (src_str is None or src_str.lower() not in PRIVATE_CHANNEL_SOURCES)
        ):
            out["ref"] = raw_ref.strip()

    out["legacy"] = _dedup_legacy([*(in_data.get("legacy") or []), in_rec["alias"]])
    # Never place PRIVATE_ONLY_WORK_ITEM_FIELDS on any work_item (even private), so future
    # private -> shared promotion never fails historical-DAG privacy checks.
    for pkey in PRIVATE_ONLY_FIELDS:
        out.pop(pkey, None)

    clean = model.validate("work_item", out)
    fb = _build_feedback_sidecar(in_rec, wi_id, force_raw_provenance=(not is_tel))
    return clean, fb


def _convert_task(task_rec: dict, parent_wi_id: str) -> dict:
    t_data = task_rec["data"]
    out = _clean_version_data_no_private(t_data)
    # Preserve non-"task" original type label if present under task_type before setting type="task".
    if t_data.get("type") and t_data.get("type") != "task" and "task_type" not in out:
        out["task_type"] = t_data["type"]
    out["type"] = "task"
    out["visibility"] = "shared"
    out["parent"] = parent_wi_id
    out["status"] = _map_status(t_data.get("status"), TASK_STATUS_MAP, "ready")
    out["legacy"] = _dedup_legacy([*(t_data.get("legacy") or []), task_rec["alias"]])
    return model.validate("work_item", out)


def _remap_text_ids(value: str, id_map: dict[str, str]) -> str:
    if value in id_map:
        return id_map[value]
    out = value
    for old_id, new_id in id_map.items():
        if old_id in out:
            out = out.replace(old_id, new_id)
    return out


def _remap_ref_with_suffix(
    value: str,
    id_map: dict[str, str],
    alias_map: dict[str, str],
    alias_map_ci: dict[str, str],
    *,
    prefer_alias: bool = False,
) -> str:
    """Remap a ref string via id_map/alias_map, preserving any `:suffix` or `.suffix` (e.g. `.AC1`)."""
    def _lookup(token: str) -> str | None:
        if token in id_map:
            return model.alias_of(id_map[token]) if prefer_alias else id_map[token]
        if token in alias_map:
            return alias_map[token]
        upper = token.upper()
        if upper in alias_map_ci:
            return alias_map_ci[upper]
        return None

    direct = _lookup(value)
    if direct is not None:
        return direct
    for sep in (":", "."):
        if sep in value:
            base, suffix = value.split(sep, 1)
            mapped = _lookup(base)
            if mapped is not None:
                return f"{mapped}{sep}{suffix}"
    return value


def _is_purged_ref(value: str, purged_ids: set[str], purged_aliases_upper: set[str]) -> bool:
    if value in purged_ids or value.upper() in purged_aliases_upper:
        return True
    for sep in (":", "."):
        if sep in value:
            base = value.split(sep, 1)[0]
            if base in purged_ids or base.upper() in purged_aliases_upper:
                return True
    return False


def _remap_other_record_data(
    kind: str,
    data: dict,
    id_map: dict[str, str],
    alias_map: dict[str, str],
    purged_ids: set[str],
    new_heads: dict[str, str],
    *,
    purged_aliases: set[str] | None = None,
) -> tuple[dict, bool]:
    """Update internal ID references inside decision/check/testrun/release/research/note records."""
    changed = False
    out = dict(data)
    alias_map_ci = {k.upper(): v for k, v in alias_map.items()}
    purged_aliases_upper = {a.upper() for a in (purged_aliases or set())}

    # 1. `import_links`: list of [src, rel, dst]
    if isinstance(out.get("import_links"), list):
        new_links = []
        seen_links: set[tuple[str, str, str]] = set()
        for entry in out["import_links"]:
            if not isinstance(entry, list) or len(entry) != 3:
                new_links.append(entry)
                continue
            s, r, d = entry
            if r == "led_to" or s in purged_ids or d in purged_ids:
                changed = True
                continue
            ns = id_map.get(s, s)
            nd = id_map.get(d, d)
            if ns == nd:
                changed = True
                continue
            if ns != s or nd != d:
                changed = True
            key = (ns, r, nd)
            if key not in seen_links:
                seen_links.add(key)
                new_links.append([ns, r, nd])
            else:
                changed = True
        if changed:
            out["import_links"] = new_links

    # 2. `check` upstream tracking: `source_rev`, `source_links`, `derived_from`
    if kind == "check":
        if isinstance(out.get("source_rev"), dict):
            new_sr = {}
            sr_changed = False
            for k, v in out["source_rev"].items():
                if k in purged_ids:
                    sr_changed = True
                    continue
                nk = id_map.get(k, k)
                nv = new_heads.get(nk, v) if nk != k else v
                if nk != k or nv != v:
                    sr_changed = True
                new_sr[nk] = nv
            if sr_changed:
                out["source_rev"] = new_sr
                changed = True
        if isinstance(out.get("source_links"), dict):
            new_sl = {}
            sl_changed = False
            for k, sigs in out["source_links"].items():
                if k in purged_ids:
                    sl_changed = True
                    continue
                nk = id_map.get(k, k)
                if nk != k:
                    sl_changed = True
                if isinstance(sigs, list):
                    nsigs = []
                    for sig in sigs:
                        if isinstance(sig, str):
                            nsig = _remap_text_ids(sig, id_map)
                            if nsig != sig:
                                sl_changed = True
                            nsigs.append(nsig)
                        else:
                            nsigs.append(sig)
                    new_sl[nk] = nsigs
                else:
                    new_sl[nk] = sigs
            if sl_changed:
                out["source_links"] = new_sl
                changed = True
        if isinstance(out.get("derived_from"), list):
            new_df = []
            df_changed = False
            for entry in out["derived_from"]:
                if isinstance(entry, str):
                    mapped = _remap_ref_with_suffix(entry, id_map, alias_map, alias_map_ci, prefer_alias=False)
                    if mapped != entry:
                        df_changed = True
                    new_df.append(mapped)
                else:
                    new_df.append(entry)
            if df_changed:
                out["derived_from"] = new_df
                changed = True

    # 2b. `testrun` verifies targets (string or list of aliases/IDs matched directly against WI- aliases)
    if kind == "testrun" and "verifies" in out:
        raw_v = out.get("verifies")
        if isinstance(raw_v, str):
            mapped = _remap_ref_with_suffix(raw_v, id_map, alias_map, alias_map_ci, prefer_alias=True)
            if mapped != raw_v:
                out["verifies"] = mapped
                changed = True
        elif isinstance(raw_v, list):
            new_v: list[Any] = []
            seen_v: set[str] = set()
            v_changed = False
            for entry in raw_v:
                if isinstance(entry, str):
                    if _is_purged_ref(entry, purged_ids, purged_aliases_upper):
                        v_changed = True
                        continue
                    mapped = _remap_ref_with_suffix(entry, id_map, alias_map, alias_map_ci, prefer_alias=True)
                    if mapped != entry:
                        v_changed = True
                    if mapped not in seen_v:
                        seen_v.add(mapped)
                        new_v.append(mapped)
                    else:
                        v_changed = True
                else:
                    new_v.append(entry)
            if v_changed:
                out["verifies"] = new_v
                changed = True

    # 3. Direct ref fields on non-work-item records (`intake_ref`, `iteration_ref`, `work_item_ref`,
    #    `intake`, `iteration`, `work_items`)
    for field in ("intake_ref", "iteration_ref", "work_item_ref", "intake", "iteration"):
        val = out.get(field)
        if isinstance(val, str):
            mapped = _remap_ref_with_suffix(val, id_map, alias_map, alias_map_ci, prefer_alias=False)
            if mapped != val:
                out[field] = mapped
                changed = True
        elif isinstance(val, list):
            new_vals = []
            f_changed = False
            for item in val:
                if isinstance(item, str):
                    mapped = _remap_ref_with_suffix(item, id_map, alias_map, alias_map_ci, prefer_alias=False)
                    if mapped != item:
                        f_changed = True
                    new_vals.append(mapped)
                else:
                    new_vals.append(item)
            if f_changed:
                out[field] = new_vals
                changed = True
    if isinstance(out.get("work_items"), list):
        new_wis = []
        wi_changed = False
        for item in out["work_items"]:
            if isinstance(item, str):
                mapped = _remap_ref_with_suffix(item, id_map, alias_map, alias_map_ci, prefer_alias=False)
                if mapped != item:
                    wi_changed = True
                new_wis.append(mapped)
            else:
                new_wis.append(item)
        if wi_changed:
            out["work_items"] = new_wis
            changed = True

    if changed:
        out = model.validate(kind, out, allow_legacy_decided_by=out.get("decided_by"))
    return out, changed


def _read_legacy_db(db_path: Path) -> dict[str, Any]:
    """Read all records, versions, version_ctx, conflicts, link_events, and meta from legacy SQLite."""
    if db_path.is_symlink():
        raise MigrationError("security", f"refusing to read symlinked database: {db_path}")
    if not db_path.is_file():
        raise MigrationError("not_found", f"database not found: {db_path}")
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}
        if meta.get("schema") != "1":
            raise MigrationError("schema", f"unsupported store schema: {meta.get('schema')!r}")

        ctx_map: dict[str, dict] = {}
        has_ctx = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='version_ctx'"
        ).fetchone()
        if has_ctx:
            for r in conn.execute("SELECT hash, ctx FROM version_ctx"):
                ctx_map[r["hash"]] = json.loads(r["ctx"])

        versions_by_hash: dict[str, dict] = {}
        versions_by_id: dict[str, list[dict]] = defaultdict(list)
        for r in conn.execute("SELECT * FROM versions ORDER BY rev, hash"):
            v = {
                "hash": r["hash"],
                "id": r["id"],
                "kind": r["kind"],
                "parents": json.loads(r["parents"]),
                "rev": r["rev"],
                "data": json.loads(r["data"]),
                "device": r["device"],
                "at": r["at"],
                **ctx_map.get(r["hash"], {}),
            }
            versions_by_hash[v["hash"]] = v
            versions_by_id[v["id"]].append(v)

        records: dict[str, dict] = {}
        for r in conn.execute("SELECT id, kind, alias, head FROM records ORDER BY id"):
            head_v = versions_by_hash[r["head"]]
            records[r["id"]] = {
                "id": r["id"],
                "kind": r["kind"],
                "alias": r["alias"],
                "head": r["head"],
                "rev": head_v["rev"],
                "device": head_v["device"],
                "at": head_v["at"],
                "data": head_v["data"],
            }

        conflicts = [
            {"id": r["id"], "theirs": r["theirs"], "detected_at": r["detected_at"]}
            for r in conn.execute("SELECT id, theirs, detected_at FROM conflicts ORDER BY id, theirs")
        ]

        link_events = [
            {
                "event_id": r["event_id"],
                "src": r["src"],
                "rel": r["rel"],
                "dst": r["dst"],
                "op": r["op"],
                "removes": json.loads(r["removes"]),
                "device": r["device"],
                "at": r["at"],
            }
            for r in conn.execute("SELECT * FROM link_events ORDER BY at, event_id")
        ]
    finally:
        conn.close()

    return {
        "meta": meta,
        "records": records,
        "versions_by_id": versions_by_id,
        "versions_by_hash": versions_by_hash,
        "conflicts": conflicts,
        "link_events": link_events,
    }


def _active_link_events(events: list[dict]) -> list[dict]:
    removed = {eid for e in events if e["op"] == "remove" for eid in e["removes"]}
    return [e for e in events if e["op"] == "add" and e["event_id"] not in removed]


def _make_preserved_version(
    ident: str,
    kind: str,
    parents: list[str],
    parent_revs: list[int],
    data: dict,
    device: str,
    at: str,
) -> dict:
    model.canonical(data)
    rev = 1 + max(parent_revs, default=0)
    return {
        "hash": model.version_hash(ident, kind, parents, data, rev),
        "id": ident,
        "kind": kind,
        "parents": sorted(parents),
        "rev": rev,
        "data": data,
        "device": device,
        "at": at,
    }


def build_migrated_store(
    legacy: dict[str, Any],
    dst_db,
    *,
    purge_projects: set[str] | None = None,
) -> dict[str, Any]:
    """Populate `dst_db` (an empty initialized Backend) from `legacy` and return migration stats."""
    purge = {p for p in (purge_projects or set()) if p}
    records: dict[str, dict] = legacy["records"]
    versions_by_id: dict[str, list[dict]] = legacy["versions_by_id"]
    active_links = _active_link_events(legacy["link_events"])
    device_id = legacy["meta"].get("device") or dst_db.device_id() or f"dev-{uuid.uuid4()}"

    warnings: list[str] = []

    # 1. Identify purged records (by project slug, plus any task whose parent is purged).
    purged: dict[str, dict] = {}
    for rid, rec in records.items():
        if _projects_of(rec["data"]) & purge:
            purged[rid] = rec
    # Cascade purge to tasks whose parent was purged.
    changed_purge = True
    while changed_purge:
        changed_purge = False
        for rid, rec in records.items():
            if rid in purged:
                continue
            if rec["kind"] == "task":
                parent = rec["data"].get("parent")
                if parent in purged:
                    purged[rid] = rec
                    changed_purge = True
                    warnings.append(f"purged task {rec['alias']} ({rid}) because parent {parent} was purged")

    remaining = {rid: rec for rid, rec in records.items() if rid not in purged}
    purged_ids = set(purged)
    purged_aliases = {rec["alias"] for rec in purged.values() if rec.get("alias")}
    purged_aliases_upper = {a.upper() for a in purged_aliases}
    alias_to_old_id = {rec["alias"]: rid for rid, rec in remaining.items() if rec.get("alias")}
    alias_to_old_id_ci = {k.upper(): v for k, v in alias_to_old_id.items()}

    # 2. Analyze active `led_to` graph among remaining records.
    led_out: dict[str, list[str]] = defaultdict(list)
    led_in: dict[str, list[str]] = defaultdict(list)
    dropped_led_to_dangling = 0
    for e in active_links:
        if e["rel"] != "led_to":
            continue
        s, d = e["src"], e["dst"]
        if s in purged_ids or d in purged_ids:
            continue
        if s not in remaining or d not in remaining:
            dropped_led_to_dangling += 1
            warnings.append(f"dropped dangling led_to link {s} -> {d}")
            continue
        if d not in led_out[s]:
            led_out[s].append(d)
        if s not in led_in[d]:
            led_in[d].append(s)
    for k in led_out:
        led_out[k].sort()
    for k in led_in:
        led_in[k].sort()

    # 3. Classify intake / iteration / task records.
    id_map: dict[str, str] = {}
    alias_map: dict[str, str] = {}
    fb_map: dict[str, str] = {}  # old intake id -> fb_id
    handled_intakes: set[str] = set()
    handled_iterations: set[str] = set()

    # Defer writes in dependency order (parents before children) into a staging map.
    staged_wis: list[tuple[str, dict, str, str]] = []  # (wi_id, clean_data, device, at)
    staged_fbs: list[tuple[str, str, dict, str, str]] = []  # (fb_id, wi_id, clean_data, device, at)
    extra_relates_links: list[tuple[str, str, str]] = []  # (src_wi, dst_wi, at)

    counts = Counter()

    def _stage_fb(in_id: str, wi_id: str, fb_tuple: tuple[str, dict, str, str] | None):
        if fb_tuple is None:
            return
        fb_id, fb_data, fb_dev, fb_at = fb_tuple
        fb_map[in_id] = fb_id
        staged_fbs.append((fb_id, wi_id, fb_data, fb_dev, fb_at))
        counts["feedback_created"] += 1

    # 3a. 1:1 intake -> iteration merges
    for in_id in sorted(led_out):
        if remaining[in_id]["kind"] != "intake":
            continue
        targets = [t for t in led_out[in_id] if remaining[t]["kind"] == "iteration"]
        if len(targets) != 1:
            continue
        it_id = targets[0]
        sources = [s for s in led_in[it_id] if remaining[s]["kind"] == "intake"]
        if len(sources) != 1:
            continue
        wi_id = model.deterministic_id("work_item", f"migrate:merge:{it_id}:{in_id}")
        in_rec = remaining[in_id]
        it_rec = remaining[it_id]
        clean, fb = _merge_1to1(it_rec, in_rec, wi_id)
        wi_alias = model.alias_of(wi_id)
        id_map[it_id] = wi_id
        id_map[in_id] = wi_id
        alias_map[it_rec["alias"]] = wi_alias
        alias_map[in_rec["alias"]] = wi_alias
        handled_intakes.add(in_id)
        handled_iterations.add(it_id)
        # Preserve the latest timestamp of the pair so velocity charts stay accurate.
        at = max(it_rec["at"], in_rec["at"])
        staged_wis.append((wi_id, clean, it_rec["device"] or device_id, at))
        _stage_fb(in_id, wi_id, fb)
        counts["merged_1to1"] += 1

    # 3b. N:1 multiple intakes -> 1 iteration (epic parent + child work_items)
    for it_id in sorted(led_in):
        if it_id in handled_iterations or remaining[it_id]["kind"] != "iteration":
            continue
        sources = [s for s in led_in[it_id] if s not in handled_intakes and remaining[s]["kind"] == "intake"]
        if len(sources) <= 1:
            continue
        it_rec = remaining[it_id]
        parent_wi_id = model.deterministic_id("work_item", f"migrate:it:{it_id}")
        parent_alias = model.alias_of(parent_wi_id)
        child_aliases = {remaining[s]["alias"] for s in sources}
        parent_clean = _convert_standalone_iteration(it_rec, wtype="epic", exclude_legacy=child_aliases)
        id_map[it_id] = parent_wi_id
        alias_map[it_rec["alias"]] = parent_alias
        handled_iterations.add(it_id)
        staged_wis.append((parent_wi_id, parent_clean, it_rec["device"] or device_id, it_rec["at"]))
        counts["n_to_1_epics"] += 1

        for in_id in sources:
            in_rec = remaining[in_id]
            child_wi_id = model.deterministic_id("work_item", f"migrate:in:{in_id}")
            child_alias = model.alias_of(child_wi_id)
            mapped_st = _map_status(in_rec["data"].get("status"), INTAKE_STATUS_MAP, "intake")
            is_tel = _is_telemetry_intake(in_rec["data"])
            vis = "shared" if (mapped_st in SHARED_ELIGIBLE_STATUSES and not is_tel) else "private"
            child_clean, fb = _convert_intake(in_rec, child_wi_id, visibility=vis, parent_id=parent_wi_id)
            id_map[in_id] = child_wi_id
            alias_map[in_rec["alias"]] = child_alias
            handled_intakes.add(in_id)
            staged_wis.append((child_wi_id, child_clean, in_rec["device"] or device_id, in_rec["at"]))
            _stage_fb(in_id, child_wi_id, fb)
            counts["n_to_1_children"] += 1

    # 3c. 1:N 1 intake -> multiple iterations (parent shared work_item + child iterations)
    for in_id in sorted(led_out):
        if in_id in handled_intakes or remaining[in_id]["kind"] != "intake":
            continue
        targets = [t for t in led_out[in_id] if t not in handled_iterations and remaining[t]["kind"] == "iteration"]
        if len(targets) <= 1:
            continue
        in_rec = remaining[in_id]
        if _is_telemetry_intake(in_rec["data"]):
            # A private telemetry intake must never parent shared iterations (contract §2.4).
            # Migrate each target iteration as a standalone shared work_item, then attach the
            # telemetry intake as a private child of the first target and `relates` to the rest.
            target_wi_ids: list[str] = []
            for it_id in targets:
                it_rec = remaining[it_id]
                target_wi_id = model.deterministic_id("work_item", f"migrate:it:{it_id}")
                target_clean = _convert_standalone_iteration(it_rec, exclude_legacy={in_rec["alias"]})
                id_map[it_id] = target_wi_id
                alias_map[it_rec["alias"]] = model.alias_of(target_wi_id)
                handled_iterations.add(it_id)
                staged_wis.append((target_wi_id, target_clean, it_rec["device"] or device_id, it_rec["at"]))
                target_wi_ids.append(target_wi_id)
                counts["standalone_iterations"] += 1

            tel_wi_id = model.deterministic_id("work_item", f"migrate:in:{in_id}")
            tel_clean, fb = _convert_intake(
                in_rec, tel_wi_id, visibility="private", parent_id=target_wi_ids[0]
            )
            id_map[in_id] = tel_wi_id
            alias_map[in_rec["alias"]] = model.alias_of(tel_wi_id)
            handled_intakes.add(in_id)
            staged_wis.append((tel_wi_id, tel_clean, in_rec["device"] or device_id, in_rec["at"]))
            _stage_fb(in_id, tel_wi_id, fb)
            for extra_t in target_wi_ids[1:]:
                extra_relates_links.append((tel_wi_id, extra_t, in_rec["at"]))
            counts["standalone_telemetry_intakes"] += 1
            warnings.append(
                f"1:N telemetry intake {in_rec['alias']} attached as private child of {target_wi_ids[0]} "
                "with relates links to remaining targets (cannot parent shared work_items)"
            )
            continue
        parent_wi_id = model.deterministic_id("work_item", f"migrate:in:{in_id}")
        parent_alias = model.alias_of(parent_wi_id)
        parent_clean, fb = _convert_intake(in_rec, parent_wi_id, visibility="shared")
        id_map[in_id] = parent_wi_id
        alias_map[in_rec["alias"]] = parent_alias
        handled_intakes.add(in_id)
        staged_wis.append((parent_wi_id, parent_clean, in_rec["device"] or device_id, in_rec["at"]))
        _stage_fb(in_id, parent_wi_id, fb)
        counts["one_to_n_parents"] += 1

        for it_id in targets:
            it_rec = remaining[it_id]
            child_wi_id = model.deterministic_id("work_item", f"migrate:it:{it_id}")
            child_alias = model.alias_of(child_wi_id)
            child_clean = _convert_standalone_iteration(
                it_rec, parent_id=parent_wi_id, exclude_legacy={in_rec["alias"]}
            )
            id_map[it_id] = child_wi_id
            alias_map[it_rec["alias"]] = child_alias
            handled_iterations.add(it_id)
            staged_wis.append((child_wi_id, child_clean, it_rec["device"] or device_id, it_rec["at"]))
            counts["one_to_n_children"] += 1

    # 3d. Standalone iterations (no handled led_to)
    for it_id in sorted(rid for rid, r in remaining.items() if r["kind"] == "iteration" and rid not in handled_iterations):
        it_rec = remaining[it_id]
        wi_id = model.deterministic_id("work_item", f"migrate:it:{it_id}")
        clean = _convert_standalone_iteration(it_rec)
        id_map[it_id] = wi_id
        alias_map[it_rec["alias"]] = model.alias_of(wi_id)
        handled_iterations.add(it_id)
        staged_wis.append((wi_id, clean, it_rec["device"] or device_id, it_rec["at"]))
        counts["standalone_iterations"] += 1

    # 3e. Standalone intakes (no handled led_to; includes any leftover N:M intakes defensively)
    staged_visibility = {wid: c.get("visibility") for wid, c, _, _ in staged_wis}
    for in_id in sorted(rid for rid, r in remaining.items() if r["kind"] == "intake" and rid not in handled_intakes):
        in_rec = remaining[in_id]
        wi_id = model.deterministic_id("work_item", f"migrate:in:{in_id}")
        # Defensive check for N:M where target iterations were already created above
        extra_targets = [id_map[t] for t in led_out.get(in_id, []) if t in id_map]
        parent_id = extra_targets[0] if extra_targets else None
        if len(extra_targets) > 1:
            warnings.append(f"N:M led_to intake {in_rec['alias']} attached to {parent_id}; extra targets linked via relates")
            for extra_t in extra_targets[1:]:
                extra_relates_links.append((wi_id, extra_t, in_rec["at"]))
        parent_is_shared = bool(parent_id and staged_visibility.get(parent_id) == "shared")
        vis = "shared" if (parent_is_shared and not _is_telemetry_intake(in_rec["data"])) else "private"
        clean, fb = _convert_intake(in_rec, wi_id, visibility=vis, parent_id=parent_id)
        id_map[in_id] = wi_id
        alias_map[in_rec["alias"]] = model.alias_of(wi_id)
        handled_intakes.add(in_id)
        staged_wis.append((wi_id, clean, in_rec["device"] or device_id, in_rec["at"]))
        staged_visibility[wi_id] = clean.get("visibility")
        _stage_fb(in_id, wi_id, fb)
        if _is_telemetry_intake(in_rec["data"]):
            counts["standalone_telemetry_intakes"] += 1
        else:
            counts["standalone_work_intakes"] += 1

    # 3f. Tasks -> child work_items (type="task", visibility="shared")
    for task_id in sorted(rid for rid, r in remaining.items() if r["kind"] == "task"):
        t_rec = remaining[task_id]
        old_parent = t_rec["data"].get("parent")
        if not old_parent or old_parent not in id_map:
            raise MigrationError(
                "invalid",
                f"task {t_rec['alias']} ({task_id}) has missing or unmapped parent {old_parent!r}",
            )
        parent_wi_id = id_map[old_parent]
        wi_id = model.deterministic_id("work_item", f"migrate:task:{task_id}")
        clean = _convert_task(t_rec, parent_wi_id)
        id_map[task_id] = wi_id
        alias_map[t_rec["alias"]] = model.alias_of(wi_id)
        staged_wis.append((wi_id, clean, t_rec["device"] or device_id, t_rec["at"]))
        counts["tasks_migrated"] += 1

    # 4. Fix internal ref fields (`duplicate_of`, `regressed_from`, `pre_release_modes`,
    #    `work_items`, `merged`) on staged work_items now that `id_map` is complete.
    alias_map_ci = {k.upper(): v for k, v in alias_map.items()}
    fixed_staged_wis: list[tuple[str, dict, str, str]] = []
    for wi_id, clean, dev, at in staged_wis:
        updated_clean = dict(clean)
        wi_changed = False

        for single_field in ("duplicate_of", "regressed_from"):
            val = updated_clean.get(single_field)
            if isinstance(val, str):
                mapped = _remap_ref_with_suffix(val, id_map, alias_map, alias_map_ci, prefer_alias=False)
                if mapped != val:
                    updated_clean[single_field] = mapped
                    wi_changed = True

        prm = updated_clean.get("pre_release_modes")
        if isinstance(prm, dict):
            new_prm: dict[str, Any] = {}
            prm_changed = False
            for k, v in prm.items():
                if not isinstance(k, str):
                    new_prm[k] = v
                    continue
                if k in purged_ids or k.upper() in purged_aliases_upper:
                    prm_changed = True
                    continue
                nk = id_map.get(k)
                if nk is None:
                    old_id_for_alias = alias_to_old_id.get(k) or alias_to_old_id_ci.get(k.upper())
                    if old_id_for_alias and old_id_for_alias in id_map:
                        nk = id_map[old_id_for_alias]
                if nk is None:
                    nk = k
                if nk != k:
                    prm_changed = True
                new_prm[nk] = v
            if prm_changed:
                if new_prm:
                    updated_clean["pre_release_modes"] = new_prm
                else:
                    for pk in (
                        "pre_release_modes",
                        "pre_release_mode_source",
                        "pre_release_mode_confirmed",
                        "pre_release_mode_reason",
                    ):
                        updated_clean.pop(pk, None)
                wi_changed = True

        for list_field in ("work_items", "merged"):
            vals = updated_clean.get(list_field)
            if isinstance(vals, list):
                new_vals = []
                lv_changed = False
                for entry in vals:
                    if isinstance(entry, str):
                        if _is_purged_ref(entry, purged_ids, purged_aliases_upper):
                            lv_changed = True
                            continue
                        mapped = _remap_ref_with_suffix(entry, id_map, alias_map, alias_map_ci, prefer_alias=False)
                        if mapped != entry:
                            lv_changed = True
                        new_vals.append(mapped)
                    else:
                        new_vals.append(entry)
                if lv_changed:
                    updated_clean[list_field] = new_vals
                    wi_changed = True
            elif isinstance(vals, str) and list_field == "merged":
                mapped = _remap_ref_with_suffix(vals, id_map, alias_map, alias_map_ci, prefer_alias=False)
                if mapped != vals:
                    updated_clean[list_field] = mapped
                    wi_changed = True

        fixed_staged_wis.append((wi_id, updated_clean if wi_changed else clean, dev, at))

    # 5. Write staged work_items (parents before children) and feedback sidecars to dst_db.
    new_heads: dict[str, str] = {}
    with dst_db.tx():
        # Topological pass: write parentless work_items first, then children whose parent exists.
        pending = list(fixed_staged_wis)
        written_wis: set[str] = set()
        while pending:
            next_pending = []
            progressed = False
            for wi_id, clean, dev, at in pending:
                p = clean.get("parent")
                if p is not None and p not in written_wis:
                    next_pending.append((wi_id, clean, dev, at))
                    continue
                v = _make_preserved_version(wi_id, "work_item", [], [], clean, dev, at)
                dst_db.put_version(v)
                dst_db.set_head(wi_id, "work_item", model.alias_of(wi_id), v["hash"])
                ops._check_parent(dst_db, clean, ident=wi_id)
                written_wis.add(wi_id)
                new_heads[wi_id] = v["hash"]
                progressed = True
            if not progressed:
                raise MigrationError("invalid", f"parent cycle among migrated work_items: {[x[0] for x in next_pending]}")
            pending = next_pending

        for fb_id, _wi_id, fb_data, fb_dev, fb_at in staged_fbs:
            v = _make_preserved_version(fb_id, "feedback", [], [], fb_data, fb_dev, fb_at)
            dst_db.put_version(v)
            dst_db.set_head(fb_id, "feedback", model.alias_of(fb_id), v["hash"])
            new_heads[fb_id] = v["hash"]

        # 6. Copy non-work-item records (decision, check, testrun, release, research, note).
        for rid in sorted(rid for rid, r in remaining.items() if r["kind"] not in LEGACY_KINDS):
            rec = remaining[rid]
            kind = rec["kind"]
            if kind not in model.KINDS:
                raise MigrationError("invalid", f"unexpected record kind {kind!r} on {rid}")
            # Copy existing valid version history verbatim.
            for ver in versions_by_id[rid]:
                ops._check_version(ver)
                dst_db.put_version(ver)
            head_hash = rec["head"]
            new_data, data_changed = _remap_other_record_data(
                kind,
                rec["data"],
                id_map,
                alias_map,
                purged_ids,
                new_heads,
                purged_aliases=purged_aliases,
            )
            if data_changed:
                v = _make_preserved_version(
                    rid,
                    kind,
                    [head_hash],
                    [rec["rev"]],
                    new_data,
                    device_id,
                    rec["at"],
                )
                dst_db.put_version(v)
                head_hash = v["hash"]
                counts[f"{kind}_remapped"] += 1
            dst_db.set_head(rid, kind, rec["alias"], head_hash)
            new_heads[rid] = head_hash
            counts[f"kept_{kind}"] += 1

        # Preserve any open conflicts on kept non-work-item records.
        for c in legacy["conflicts"]:
            cid = c["id"]
            if cid in remaining and remaining[cid]["kind"] not in LEGACY_KINDS:
                dst_db.add_conflict(cid, c["theirs"], c["detected_at"])

        # 7. Migrate active link_events + add FB --sources--> WI links.
        migrated_ids = {r["id"] for r in dst_db.records()}
        emitted_links: set[tuple[str, str, str]] = set()
        link_stats = Counter()

        for e in active_links:
            rel = e["rel"]
            if rel == "led_to":
                link_stats["dropped_led_to"] += 1
                continue
            orig_src, orig_dst = e["src"], e["dst"]
            if orig_src in purged_ids or orig_dst in purged_ids:
                link_stats["dropped_purged"] += 1
                continue
            new_src = id_map.get(orig_src, orig_src)
            new_dst = id_map.get(orig_dst, orig_dst)
            if new_src not in migrated_ids:
                link_stats["dropped_dangling"] += 1
                warnings.append(f"dropped link with missing src {orig_src} ({rel} -> {orig_dst})")
                continue
            if _is_record_id(new_dst) and new_dst not in migrated_ids:
                link_stats["dropped_dangling"] += 1
                warnings.append(f"dropped link with missing dst {orig_dst} ({orig_src} -{rel}-> {orig_dst})")
                continue
            if new_src == new_dst:
                link_stats["dropped_self_link"] += 1
                continue
            triple = (new_src, rel, new_dst)
            if triple in emitted_links:
                link_stats["deduplicated"] += 1
                continue
            emitted_links.add(triple)
            if new_src == orig_src and new_dst == orig_dst:
                eid = e["event_id"]
            else:
                prefix = ops.IMPORT_LINK_PREFIX if e["event_id"].startswith(ops.IMPORT_LINK_PREFIX) else "lnk-"
                eid = f"{prefix}{uuid.uuid5(MIGRATION_NAMESPACE, f'link:{new_src}:{rel}:{new_dst}')}"
            dst_db.put_link_event({
                "event_id": eid,
                "src": new_src,
                "rel": rel,
                "dst": new_dst,
                "op": "add",
                "removes": [],
                "device": e["device"],
                "at": e["at"],
            })
            link_stats["migrated"] += 1

        for src_wi, dst_wi, at in extra_relates_links:
            triple = (src_wi, "relates", dst_wi)
            if src_wi != dst_wi and triple not in emitted_links:
                emitted_links.add(triple)
                eid = f"lnk-{uuid.uuid5(MIGRATION_NAMESPACE, f'link:{src_wi}:relates:{dst_wi}')}"
                dst_db.put_link_event({
                    "event_id": eid,
                    "src": src_wi,
                    "rel": "relates",
                    "dst": dst_wi,
                    "op": "add",
                    "removes": [],
                    "device": device_id,
                    "at": at,
                })
                link_stats["added_nm_relates"] += 1

        for fb_id, wi_id, _fb_data, fb_dev, fb_at in staged_fbs:
            triple = (fb_id, "sources", wi_id)
            if triple not in emitted_links:
                emitted_links.add(triple)
                eid = f"lnk-{uuid.uuid5(MIGRATION_NAMESPACE, f'sources:{fb_id}:{wi_id}')}"
                dst_db.put_link_event({
                    "event_id": eid,
                    "src": fb_id,
                    "rel": "sources",
                    "dst": wi_id,
                    "op": "add",
                    "removes": [],
                    "device": fb_dev or device_id,
                    "at": fb_at,
                })
                link_stats["added_feedback_sources"] += 1

    purged_report = [
        {"id": rid, "kind": rec["kind"], "alias": rec["alias"], "title": rec["data"].get("title")}
        for rid, rec in sorted(purged.items())
    ]

    # Collect legacy ref expectations for invariant verification.
    legacy_expectations: dict[str, str] = {}
    for old_id, new_wi_id in id_map.items():
        old_rec = remaining[old_id]
        legacy_expectations[old_rec["alias"]] = new_wi_id

    return {
        "id_map": id_map,
        "alias_map": alias_map,
        "feedback_map": fb_map,
        "purged": purged_report,
        "purged_ids": sorted(purged_ids),
        "counts": dict(counts),
        "link_stats": dict(link_stats),
        "legacy_expectations": legacy_expectations,
        "warnings": warnings,
    }


def verify_migrated_store(
    db,
    adapter,
    *,
    legacy_expectations: dict[str, str] | None = None,
    purged_ids: set[str] | None = None,
    purge_projects: set[str] | None = None,
    legacy_ids: set[str] | None = None,
    legacy_aliases: set[str] | None = None,
) -> dict[str, Any]:
    """Run all post-migration invariant checks. Fails closed if any check finds violations."""
    errors: list[str] = []
    purged_id_set = set(purged_ids or set())
    purge_proj_set = {p for p in (purge_projects or set()) if p}
    legacy_id_set = set(legacy_ids or set())
    legacy_alias_upper = {a.upper() for a in (legacy_aliases or set())}
    if legacy_expectations:
        legacy_alias_upper |= {a.upper() for a in legacy_expectations}

    def _has_legacy_ref(val: Any) -> bool:
        if not isinstance(val, str):
            return False
        if val in legacy_id_set or val in purged_id_set or val.upper() in legacy_alias_upper:
            return True
        if _is_record_id(val) and val.split("-", 1)[0] in LEGACY_PREFIXES:
            return True
        for sep in (":", "."):
            if sep in val:
                base = val.split(sep, 1)[0]
                if base in legacy_id_set or base in purged_id_set or base.upper() in legacy_alias_upper:
                    return True
                if _is_record_id(base) and base.split("-", 1)[0] in LEGACY_PREFIXES:
                    return True
        return False

    with db.tx():
        recs = db.records()
        rec_by_id = {r["id"]: r for r in recs}
        kind_counts = Counter(r["kind"] for r in recs)

        # 1. Zero legacy kinds remain
        legacy_present = [r["id"] for r in recs if r["kind"] in LEGACY_KINDS or r["kind"] not in model.KINDS]
        if legacy_present:
            errors.append(f"legacy or unknown record kinds remain: {legacy_present[:10]}")

        # 2. Schema validation, version hash integrity, privacy across ALL versions, purged project check
        versions_checked = 0
        shared_wi_count = 0
        private_wi_count = 0
        for rec in recs:
            rid, kind = rec["id"], rec["kind"]
            if rid in purged_id_set:
                errors.append(f"purged record still present: {rid}")
            vers = db.versions(rid)
            if not vers:
                errors.append(f"record {rid} has no versions")
                continue
            head_v = db.get_version(rec["head"])
            if head_v is None or head_v["id"] != rid or head_v["kind"] != kind:
                errors.append(f"record {rid} head {rec['head']} is missing or mismatched")
                continue
            for v in vers:
                versions_checked += 1
                try:
                    ops._check_version(v)
                except model.ModelError as exc:
                    errors.append(f"hash mismatch on {rid} rev {v.get('rev')}: {exc}")
                if kind == "work_item":
                    vd = v.get("data") or {}
                    leaked = [k for k in PRIVATE_ONLY_FIELDS if vd.get(k) is not None]
                    if leaked:
                        errors.append(
                            f"work_item {rid} rev {v.get('rev')} carries PRIVATE_ONLY fields: {leaked}"
                        )
            data = head_v["data"]
            try:
                model.validate(kind, data, allow_legacy_decided_by=data.get("decided_by"))
            except model.ModelError as exc:
                errors.append(f"record {rid} ({kind}) fails model.validate: {exc}")
            if purge_proj_set and (_projects_of(data) & purge_proj_set):
                errors.append(f"record {rid} belongs to purged project: {_projects_of(data) & purge_proj_set}")
            if kind == "work_item":
                if data.get("visibility") == "shared":
                    shared_wi_count += 1
                else:
                    private_wi_count += 1
                prm = data.get("pre_release_modes")
                if isinstance(prm, dict):
                    for pk in prm:
                        if _has_legacy_ref(pk) or (_is_record_id(pk) and pk not in rec_by_id):
                            errors.append(f"work_item {rid} pre_release_modes has unremapped/missing key: {pk}")
            if kind in ("feedback", "work_item"):
                prep = data.get("prep")
                if isinstance(prep, dict) and isinstance(prep.get("path"), str) and prep["path"].startswith("research/intake/"):
                    errors.append(f"record {rid} ({kind}) still has legacy prep.path: {prep['path']}")
            if kind == "testrun":
                verifies = data.get("verifies")
                v_items = [verifies] if isinstance(verifies, str) else (verifies if isinstance(verifies, list) else [])
                for ve in v_items:
                    if _has_legacy_ref(ve):
                        errors.append(f"testrun {rid} verifies still has legacy ref: {ve}")
            if kind == "check":
                for df_entry in data.get("derived_from") or []:
                    if _has_legacy_ref(df_entry):
                        errors.append(f"check {rid} derived_from still has legacy ref: {df_entry}")
            if kind == "decision":
                for dfield in ("intake", "iteration", "intake_ref", "iteration_ref"):
                    dv = data.get(dfield)
                    d_items = [dv] if isinstance(dv, str) else (dv if isinstance(dv, list) else [])
                    for de in d_items:
                        if _has_legacy_ref(de):
                            errors.append(f"decision {rid} {dfield} still has legacy ref: {de}")

        # 3. Parent tree integrity (100% resolve to existing work_item, 0 cycles, no shared->private parent)
        parent_edges = 0
        for rec in recs:
            data = ops.head_data(db, rec)
            parent = data.get("parent")
            if parent is None:
                continue
            if rec["kind"] != "work_item":
                errors.append(f"non-work_item {rec['id']} has parent {parent}")
                continue
            parent_edges += 1
            if parent not in rec_by_id or rec_by_id[parent]["kind"] != "work_item":
                errors.append(f"work_item {rec['id']} parent {parent} missing or not a work_item")
                continue
            if data.get("visibility") == "shared":
                parent_vis = ops.head_data(db, rec_by_id[parent]).get("visibility")
                if parent_vis != "shared":
                    errors.append(
                        f"shared work_item {rec['id']} has non-shared parent {parent} (visibility={parent_vis!r})"
                    )
            seen = {rec["id"]}
            cur = parent
            while cur:
                if cur in seen:
                    errors.append(f"parent cycle detected involving {rec['id']}")
                    break
                seen.add(cur)
                cur_rec = rec_by_id.get(cur)
                if not cur_rec:
                    break
                cur = ops.head_data(db, cur_rec).get("parent")

        # 4. Link invariants (0 led_to, 0 dangling internal IDs, 0 self-links, 0 purged refs)
        all_link_events = db.link_events()
        led_to_events = [e["event_id"] for e in all_link_events if e["rel"] == "led_to"]
        if led_to_events:
            errors.append(f"led_to links remain: {len(led_to_events)}")

        active_links = ops.present_links(db)
        for e in active_links:
            s, rel, d = e["src"], e["rel"], e["dst"]
            if s in purged_id_set or d in purged_id_set:
                errors.append(f"link touches purged id: {s} -{rel}-> {d}")
            if s not in rec_by_id:
                errors.append(f"dangling link src: {s} -{rel}-> {d}")
            if _is_record_id(d) and d not in rec_by_id:
                errors.append(f"dangling link dst: {s} -{rel}-> {d}")
            if s == d:
                errors.append(f"self-link present: {s} -{rel}-> {d}")

        # 5. Legacy alias resolution (100% indexed uniqueness check matching ops.resolve semantics,
        #    plus direct ops.resolve() verification on all small stores and a cross-prefix sample on large stores).
        legacy_resolved = 0
        if legacy_expectations:
            alias_index: dict[str, set[str]] = defaultdict(set)
            legacy_index: dict[str, set[str]] = defaultdict(set)
            for rec in recs:
                alias_index[rec["alias"].lower()].add(rec["id"])
                for lv in ops.head_data(db, rec).get("legacy") or []:
                    if isinstance(lv, str) and lv:
                        legacy_index[lv].add(rec["id"])
            sorted_exp = sorted(legacy_expectations.items())
            direct_check: set[str]
            if len(recs) <= 300:
                direct_check = {k for k, _ in sorted_exp}
            else:
                direct_check = set()
                by_pfx: dict[str, int] = defaultdict(int)
                for ref, _ in sorted_exp:
                    pfx = ref.split("-", 1)[0]
                    if by_pfx[pfx] < 10:
                        direct_check.add(ref)
                        by_pfx[pfx] += 1

            for old_alias, expected_wi_id in sorted_exp:
                if old_alias in direct_check:
                    try:
                        got = ops.resolve(db, old_alias)
                    except model.ModelError as exc:
                        errors.append(f"legacy ref {old_alias!r} failed ops.resolve: {exc}")
                        continue
                    if got != expected_wi_id:
                        errors.append(f"legacy ref {old_alias!r} resolved to {got}, expected {expected_wi_id}")
                    else:
                        legacy_resolved += 1
                else:
                    cands = set(alias_index.get(old_alias.lower(), set()))
                    if not cands:
                        cands = set(legacy_index.get(old_alias, set()))
                    if not cands:
                        errors.append(f"legacy ref {old_alias!r} matches no record")
                    elif len(cands) > 1:
                        errors.append(f"legacy ref {old_alias!r} is ambiguous: {sorted(cands)}")
                    elif next(iter(cands)) != expected_wi_id:
                        errors.append(
                            f"legacy ref {old_alias!r} resolved to {next(iter(cands))}, expected {expected_wi_id}"
                        )
                    else:
                        legacy_resolved += 1

        # 6. Project JSONL export isolation + round-trip ops.merge into fresh empty DB
        slugs = ops.project_slugs(db)
        project_exports_checked: dict[str, dict[str, int]] = {}
        for slug in slugs:
            sel = ops.selector(db, "project", slug)
            exported_objs = list(ops.export_lines(db, include_private=False, select=sel, stable=True))
            lines = [json.dumps(x, ensure_ascii=False, sort_keys=True) for x in exported_objs]

            # Privacy scan on exported project JSONL objects
            heads_in_export = 0
            links_in_export = 0
            for obj in exported_objs:
                t = obj.get("type")
                if t == "head":
                    heads_in_export += 1
                    if obj.get("kind") in model.PRIVATE_KINDS:
                        errors.append(f"project export {slug!r} leaked private kind {obj['kind']}: {obj['id']}")
                elif t == "version":
                    if obj.get("kind") in model.PRIVATE_KINDS:
                        errors.append(f"project export {slug!r} leaked private version {obj['kind']}: {obj['id']}")
                    if obj.get("kind") == "work_item":
                        vd = obj.get("data") or {}
                        if vd.get("visibility") != "shared":
                            errors.append(f"project export {slug!r} leaked non-shared work_item: {obj['id']}")
                        leaked = [k for k in PRIVATE_ONLY_FIELDS if vd.get(k) is not None]
                        if leaked:
                            errors.append(f"project export {slug!r} leaked private fields {leaked} on {obj['id']}")
                elif t == "link_event":
                    links_in_export += 1
                    if ops._is_private_ref(db, obj["src"], unknown_wi_private=True) or ops._is_private_ref(
                        db, obj["dst"], unknown_wi_private=False
                    ):
                        errors.append(f"project export {slug!r} leaked private link: {obj['src']} -> {obj['dst']}")

            # Round-trip load + merge into fresh empty DB
            mem_src = adapter.open_memory("verify-src")
            fresh_dst = adapter.open_memory("verify-dst")
            try:
                with mem_src.tx():
                    ops.load_lines(mem_src, lines)
                with fresh_dst.tx():
                    rep = ops.merge(fresh_dst, mem_src, include_private=False)
                if rep["conflicts"] or rep["open_conflicts"]:
                    errors.append(f"project export {slug!r} round-trip merge had conflicts: {rep['conflicts']}")
                if rep["skipped_private"]:
                    errors.append(f"project export {slug!r} round-trip skipped {rep['skipped_private']} private records")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"project export {slug!r} round-trip merge failed: {exc}")
            finally:
                mem_src.close()
                fresh_dst.close()
            project_exports_checked[slug] = {"records": heads_in_export, "links": links_in_export, "lines": len(lines)}

        # 7. User JSONL export round-trip ops.merge into fresh empty DB
        user_sel = ops.selector(db, "user")
        user_objs = list(ops.export_lines(db, include_private=True, select=user_sel, stable=True))
        user_lines = [json.dumps(x, ensure_ascii=False, sort_keys=True) for x in user_objs]
        user_heads = sum(1 for o in user_objs if o.get("type") == "head")
        user_links = sum(1 for o in user_objs if o.get("type") == "link_event")
        mem_user = adapter.open_memory("verify-user-src")
        fresh_user = adapter.open_memory("verify-user-dst")
        try:
            with mem_user.tx():
                ops.load_lines(mem_user, user_lines)
            with fresh_user.tx():
                urep = ops.merge(fresh_user, mem_user, include_private=True)
            if urep["conflicts"] or urep["open_conflicts"]:
                errors.append(f"user export round-trip merge had conflicts: {urep['conflicts']}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"user export round-trip merge failed: {exc}")
        finally:
            mem_user.close()
            fresh_user.close()

    return {
        "passed": len(errors) == 0,
        "errors": errors,
        "total_records": len(recs),
        "kind_counts": dict(kind_counts),
        "work_item_visibility": {"shared": shared_wi_count, "private": private_wi_count},
        "versions_checked": versions_checked,
        "parent_edges": parent_edges,
        "active_links": len(active_links),
        "legacy_refs_resolved": legacy_resolved,
        "project_exports": project_exports_checked,
        "user_export": {"records": user_heads, "links": user_links, "lines": len(user_lines)},
    }


# -- Atomic file I/O & backup helpers ---------------------------------------

def _atomic_write_text(target: Path, content: str, mode: int | None = None) -> bool:
    if target.is_symlink():
        raise MigrationError("security", f"refusing to overwrite symlink: {target}")
    if target.parent.is_symlink():
        raise MigrationError("security", f"refusing to write under symlink dir: {target.parent}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file():
        try:
            if target.read_text(encoding="utf-8") == content:
                return False
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        if target.is_symlink():
            raise MigrationError("security", f"refusing to overwrite symlink: {target}")
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return True


def _backup_path(src: Path, backup_dst: Path) -> None:
    if src.is_symlink() or not src.exists():
        return
    backup_dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        if backup_dst.exists():
            shutil.rmtree(backup_dst)
        shutil.copytree(src, backup_dst, symlinks=True)
    else:
        shutil.copy2(src, backup_dst)


def _backup_sqlite(src: Path, backup_dst: Path) -> None:
    """Back up a SQLite database via sqlite3.Connection.backup() so uncheckpointed WAL frames are captured."""
    if src.is_symlink():
        raise MigrationError("security", f"refusing to back up symlinked SQLite database: {src}")
    if not src.is_file():
        return
    backup_dst.parent.mkdir(parents=True, exist_ok=True)
    if backup_dst.exists():
        backup_dst.unlink()
    src_conn = sqlite3.connect(str(src), timeout=30)
    dst_conn = sqlite3.connect(str(backup_dst), timeout=30)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def _backup_exports(
    export_user: Path | None,
    export_project_dir: Path | None,
    backup_dir: Path,
) -> None:
    """Back up existing JSONL export targets before any mutation."""
    exports_bak = backup_dir / "exports"
    if export_user is not None and export_user.exists() and not export_user.is_symlink():
        _backup_path(export_user, exports_bak / export_user.name)
    if export_project_dir is not None and export_project_dir.exists() and not export_project_dir.is_symlink():
        _backup_path(export_project_dir, exports_bak / "projects")


STATE_ROOT_SQLITE_RELS = (
    Path("workflow/runs.db"),
    Path("autopilot/runs.sqlite"),
)

STATE_ROOT_BACKUP_RELS = (
    Path("hitl/items.jsonl"),
    Path("workflow/runs.db"),
    Path("autopilot/runs.sqlite"),
    Path("autopilot/runs.jsonl"),
    Path("autopilot/repro-attempts.json"),
    Path("autopilot/prep-attempts.json"),
    Path("autopilot/item-failures.json"),
    Path("autopilot/reviews"),
    Path("stops"),
    Path("data/stops"),
    Path("data/worktree_bindings.json"),
    Path("research/intake"),
    Path("inputs"),
    Path("callbacks"),
)


def _backup_state_root(state_root: Path, backup_dir: Path) -> None:
    """Back up all mutable auxiliary `<state-root>` targets (using SQLite online backup for DBs)."""
    if state_root.is_symlink():
        raise MigrationError("security", f"refusing symlinked state_root: {state_root}")
    if not state_root.is_dir():
        return
    state_bak = backup_dir / "state"
    sqlite_rels = set(STATE_ROOT_SQLITE_RELS)
    for rel in STATE_ROOT_BACKUP_RELS:
        src = state_root / rel
        if not src.exists():
            continue
        if rel in sqlite_rels:
            _backup_sqlite(src, state_bak / rel)
        else:
            _backup_path(src, state_bak / rel)


# -- Auxiliary <state-root> migration ---------------------------------------

def _remap_ref(value: Any, id_map: dict[str, str], alias_map: dict[str, str]) -> Any:
    if not isinstance(value, str):
        return value
    if value in id_map:
        return id_map[value]
    if value in alias_map:
        return alias_map[value]
    return value


def _remap_json_tree(obj: Any, id_map: dict[str, str], alias_map: dict[str, str]) -> tuple[Any, bool]:
    """Recursively remap legacy IDs/aliases in structured JSON payloads."""
    if isinstance(obj, str):
        remapped = _remap_ref(obj, id_map, alias_map)
        return remapped, remapped != obj
    if isinstance(obj, list):
        changed = False
        out = []
        for item in obj:
            ni, ch = _remap_json_tree(item, id_map, alias_map)
            out.append(ni)
            changed = changed or ch
        return out, changed
    if isinstance(obj, dict):
        changed = False
        out_d = {}
        for k, v in obj.items():
            nv, ch = _remap_json_tree(v, id_map, alias_map)
            out_d[k] = nv
            changed = changed or ch
        return out_d, changed
    return obj, False


def _migrate_hitl_jsonl(
    path: Path, id_map: dict[str, str], alias_map: dict[str, str], *, apply: bool
) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {"present": False, "updated_lines": 0}
    lines = path.read_text(encoding="utf-8").splitlines()
    new_lines: list[str] = []
    updated = 0

    def _fix_origin(container: dict) -> bool:
        ch = False
        origin = container.get("origin")
        if isinstance(origin, dict):
            if origin.get("record_kind") in ("intake", "iteration", "task", "issue"):
                origin["record_kind"] = "work_item"
                ch = True
            if isinstance(origin.get("ref"), str):
                nr = _remap_ref(origin["ref"], id_map, alias_map)
                if nr != origin["ref"]:
                    origin["ref"] = nr
                    ch = True
        for old_key in ("intake_ref", "iteration_ref", "issue_ref"):
            if old_key in container:
                val = container.pop(old_key)
                if val is not None and "work_item_ref" not in container:
                    container["work_item_ref"] = _remap_ref(val, id_map, alias_map)
                ch = True
        return ch

    for raw in lines:
        if not raw.strip():
            new_lines.append(raw)
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            new_lines.append(raw)
            continue
        ch = False
        if isinstance(obj, dict):
            ch = _fix_origin(obj) or ch
            if isinstance(obj.get("set"), dict):
                ch = _fix_origin(obj["set"]) or ch
        if ch:
            updated += 1
            new_lines.append(json.dumps(obj, ensure_ascii=False))
        else:
            new_lines.append(raw)

    if apply and updated:
        _atomic_write_text(path, "\n".join(new_lines) + "\n", mode=0o600)
    return {"present": True, "lines": len(lines), "updated_lines": updated}


def _migrate_runs_sqlite(
    path: Path, id_map: dict[str, str], alias_map: dict[str, str], *, apply: bool
) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {"present": False, "updated_rows": 0}
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=15) if not apply else sqlite3.connect(str(path), timeout=15)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "runs" not in tables:
            return {"present": True, "updated_rows": 0, "skipped": "no runs table"}
        cols = [r[1] for r in conn.execute("PRAGMA table_info(runs)")]
        has_intake_ref = "intake_ref" in cols
        has_wi_ref = "work_item_ref" in cols
        has_start_args = "start_args" in cols

        select_cols = ["run_id"]
        if has_intake_ref:
            select_cols.append("intake_ref")
        if has_wi_ref:
            select_cols.append("work_item_ref")
        if has_start_args:
            select_cols.append("start_args")

        rows = conn.execute(f"SELECT {', '.join(select_cols)} FROM runs").fetchall()
        updates = []
        for row in rows:
            rec = dict(zip(select_cols, row))
            old_ref = rec.get("work_item_ref") or rec.get("intake_ref")
            new_ref = _remap_ref(old_ref, id_map, alias_map) if old_ref else old_ref
            sa_raw = rec.get("start_args")
            new_sa_raw = sa_raw
            sa_changed = False
            if isinstance(sa_raw, str) and sa_raw.strip():
                try:
                    sa_obj = json.loads(sa_raw)
                    remapped_sa, sa_changed = _remap_json_tree(sa_obj, id_map, alias_map)
                    if sa_changed:
                        new_sa_raw = json.dumps(remapped_sa, ensure_ascii=False)
                except ValueError:
                    pass
            ref_changed = (new_ref != rec.get("work_item_ref")) or (
                has_intake_ref and new_ref != rec.get("intake_ref")
            )
            if ref_changed or sa_changed or (not has_wi_ref and old_ref):
                updates.append((rec["run_id"], new_ref, new_sa_raw))

        if apply and (updates or not has_wi_ref):
            conn.execute("BEGIN IMMEDIATE")
            try:
                if not has_wi_ref:
                    conn.execute("ALTER TABLE runs ADD COLUMN work_item_ref TEXT")
                for run_id, new_ref, new_sa_raw in updates:
                    if has_intake_ref and has_start_args:
                        conn.execute(
                            "UPDATE runs SET work_item_ref=?, intake_ref=?, start_args=? WHERE run_id=?",
                            (new_ref, new_ref, new_sa_raw, run_id),
                        )
                    elif has_intake_ref:
                        conn.execute(
                            "UPDATE runs SET work_item_ref=?, intake_ref=? WHERE run_id=?",
                            (new_ref, new_ref, run_id),
                        )
                    elif has_start_args:
                        conn.execute(
                            "UPDATE runs SET work_item_ref=?, start_args=? WHERE run_id=?",
                            (new_ref, new_sa_raw, run_id),
                        )
                    else:
                        conn.execute("UPDATE runs SET work_item_ref=? WHERE run_id=?", (new_ref, run_id))
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return {
            "present": True,
            "total_rows": len(rows),
            "updated_rows": len(updates),
            "added_work_item_ref_col": not has_wi_ref,
        }
    finally:
        conn.close()


def _migrate_jsonl_ref_file(
    path: Path,
    id_map: dict[str, str],
    alias_map: dict[str, str],
    *,
    apply: bool,
    rename_keys: dict[str, str] | None = None,
) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {"present": False, "updated_lines": 0}
    lines = path.read_text(encoding="utf-8").splitlines()
    new_lines: list[str] = []
    updated = 0
    renames = rename_keys or {}
    for raw in lines:
        if not raw.strip():
            new_lines.append(raw)
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            new_lines.append(raw)
            continue
        if not isinstance(obj, dict):
            new_lines.append(raw)
            continue
        ch = False
        for old_k, new_k in renames.items():
            if old_k in obj:
                val = obj.pop(old_k)
                if val is not None and not obj.get(new_k):
                    obj[new_k] = _remap_ref(val, id_map, alias_map)
                ch = True
        remapped, tree_ch = _remap_json_tree(obj, id_map, alias_map)
        if ch or tree_ch:
            updated += 1
            new_lines.append(json.dumps(remapped, ensure_ascii=False))
        else:
            new_lines.append(raw)
    if apply and updated:
        _atomic_write_text(path, "\n".join(new_lines) + "\n", mode=0o600)
    return {"present": True, "lines": len(lines), "updated_lines": updated}


def _migrate_id_keyed_json(
    path: Path, id_map: dict[str, str], alias_map: dict[str, str], purged_ids: set[str], *, apply: bool
) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {"present": False, "remapped_keys": 0, "dropped_purged": 0}
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"present": True, "skipped": "invalid json"}
    if not isinstance(obj, dict):
        return {"present": True, "skipped": "not a dict"}

    out: dict[str, Any] = {}
    remapped_keys = 0
    dropped_purged = 0
    changed = False
    for k, v in obj.items():
        if k in purged_ids:
            dropped_purged += 1
            changed = True
            continue
        nk = _remap_ref(k, id_map, alias_map)
        if nk != k:
            remapped_keys += 1
            changed = True
        nv, vch = _remap_json_tree(v, id_map, alias_map)
        changed = changed or vch
        if nk in out and isinstance(out[nk], dict) and isinstance(nv, dict):
            if str(nv.get("at") or "") >= str(out[nk].get("at") or ""):
                out[nk] = nv
        else:
            out[nk] = nv

    if apply and changed:
        _atomic_write_text(path, json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True) + "\n", mode=0o600)
    return {"present": True, "remapped_keys": remapped_keys, "dropped_purged": dropped_purged}


def _migrate_worktree_bindings(
    path: Path, id_map: dict[str, str], alias_map: dict[str, str], *, apply: bool
) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {"present": False, "updated_bindings": 0}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"present": True, "skipped": "invalid json"}
    if not isinstance(raw, dict) or not isinstance(raw.get("bindings"), dict):
        return {"present": True, "skipped": "unexpected shape"}

    updated = 0
    for bpath, entry in raw["bindings"].items():
        if not isinstance(entry, dict):
            continue
        ch = False
        candidates = [
            entry.get("work_item_ref"),
            entry.get("iteration_ref"),
            entry.get("intake_ref"),
            entry.get("issue_ref"),
        ]
        chosen = next((c for c in candidates if isinstance(c, str) and (c in id_map or c in alias_map)), None)
        if chosen is None:
            chosen = next((c for c in candidates if isinstance(c, str) and c), None)
        remapped = _remap_ref(chosen, id_map, alias_map) if chosen else None
        if entry.get("work_item_ref") != remapped:
            entry["work_item_ref"] = remapped
            ch = True
        for old_k in ("issue_ref", "intake_ref", "iteration_ref"):
            if old_k in entry:
                del entry[old_k]
                ch = True
        if isinstance(entry.get("title"), str) and (entry["title"] in id_map or entry["title"] in alias_map):
            entry["title"] = _remap_ref(entry["title"], id_map, alias_map)
            ch = True
        if ch:
            updated += 1

    if apply and updated:
        _atomic_write_text(path, json.dumps(raw, ensure_ascii=False, indent=1) + "\n", mode=0o600)
    return {"present": True, "total_bindings": len(raw["bindings"]), "updated_bindings": updated}


def _migrate_stops_index(
    path: Path, id_map: dict[str, str], alias_map: dict[str, str], purged_ids: set[str], *, apply: bool
) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {"present": False, "updated_entries": 0}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"present": True, "skipped": "invalid json"}
    if not isinstance(raw, dict) or not isinstance(raw.get("issues"), list):
        return {"present": True, "skipped": "unexpected shape"}

    new_entries = []
    updated = 0
    dropped = 0
    for entry in raw["issues"]:
        if not isinstance(entry, dict):
            new_entries.append(entry)
            continue
        eid = entry.get("id")
        if eid in purged_ids:
            dropped += 1
            continue
        ch = False
        if isinstance(eid, str) and eid in id_map:
            new_id = id_map[eid]
            entry["id"] = new_id
            new_alias = model.alias_of(new_id)
            keys = list(entry.get("keys") or [])
            if new_alias not in keys:
                keys.insert(0, new_alias)
                entry["keys"] = keys
            ch = True
        if entry.get("kind") in ("intake", "iteration", "task", "issue"):
            entry["kind"] = "work_item"
            ch = True
        if isinstance(entry.get("ref"), str) and (entry["ref"] in id_map or entry["ref"] in alias_map):
            entry["ref"] = _remap_ref(entry["ref"], id_map, alias_map)
            ch = True
        if ch:
            updated += 1
        new_entries.append(entry)

    raw["issues"] = new_entries
    if apply and (updated or dropped):
        _atomic_write_text(path, json.dumps(raw, ensure_ascii=False, indent=1) + "\n", mode=0o600)
    return {"present": True, "updated_entries": updated, "dropped_purged": dropped}


def _migrate_stops_issues(
    path: Path,
    id_map: dict[str, str],
    alias_map: dict[str, str],
    purged_ids: set[str],
    purged_aliases: set[str] | None = None,
    *,
    apply: bool,
) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {"present": False, "updated_entries": 0}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"present": True, "skipped": "invalid json"}
    if not isinstance(raw, dict) or not isinstance(raw.get("issues"), dict):
        return {"present": True, "skipped": "unexpected shape"}

    purged_al_upper = {a.upper() for a in (purged_aliases or set())}
    new_issues: dict[str, Any] = {}
    updated = 0
    dropped = 0
    for key, entry in raw["issues"].items():
        if key in purged_ids or (isinstance(key, str) and key.upper() in purged_al_upper):
            dropped += 1
            continue
        nk = _remap_ref(key, id_map, alias_map)
        nv, vch = _remap_json_tree(entry, id_map, alias_map)
        if nk != key or vch:
            updated += 1
        if nk in new_issues and isinstance(new_issues[nk], dict) and isinstance(nv, dict):
            merged = dict(new_issues[nk])
            for mk, mv in nv.items():
                if mk not in merged or merged[mk] in (None, "", [], {}):
                    merged[mk] = mv
                elif isinstance(merged[mk], list) and isinstance(mv, list):
                    for item in mv:
                        if item not in merged[mk]:
                            merged[mk].append(item)
                elif mk in ("updated_at", "at") and str(mv) > str(merged[mk]):
                    merged[mk] = mv
            new_issues[nk] = merged
            updated += 1
        else:
            new_issues[nk] = nv
    raw["issues"] = new_issues
    if apply and (updated or dropped):
        _atomic_write_text(path, json.dumps(raw, ensure_ascii=False, indent=1) + "\n", mode=0o600)
    return {"present": True, "updated_entries": updated, "dropped_purged": dropped}


def _migrate_research_dir(
    state_root: Path,
    id_map: dict[str, str],
    alias_map: dict[str, str],
    purged_aliases: set[str],
    purged_ids: set[str],
    *,
    apply: bool,
) -> dict[str, Any]:
    src_dir = state_root / "research" / "intake"
    dst_dir = state_root / "research" / "work-items"
    if not src_dir.is_dir() or src_dir.is_symlink():
        return {"present": False, "moved": 0, "dropped_purged": 0}

    moved = 0
    dropped = 0
    skipped = 0
    for child in sorted(src_dir.iterdir()):
        if child.name.startswith("."):
            skipped += 1
            continue
        if child.name in purged_aliases or child.name in purged_ids:
            dropped += 1
            if apply:
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink(missing_ok=True)
            continue
        if child.name in alias_map:
            new_name = alias_map[child.name]
        elif child.name in id_map:
            new_name = model.alias_of(id_map[child.name])
        else:
            new_name = child.name
        moved += 1
        if apply:
            dst_dir.mkdir(parents=True, exist_ok=True)
            target = dst_dir / new_name
            if not target.exists():
                shutil.move(str(child), str(target))
            elif child.is_dir() and target.is_dir():
                for sub in child.iterdir():
                    dest_sub = target / sub.name
                    if dest_sub.exists():
                        dest_sub = target / f"{child.name}-{sub.name}"
                    shutil.move(str(sub), str(dest_sub))
                shutil.rmtree(child)
            else:
                shutil.move(str(child), str(dst_dir / f"{new_name}-{child.name}"))

    if apply and src_dir.is_dir():
        remaining = [p for p in src_dir.iterdir() if not p.name.startswith(".")]
        if not remaining and not list(src_dir.iterdir()):
            src_dir.rmdir()
    return {"present": True, "moved": moved, "dropped_purged": dropped, "skipped_hidden": skipped}


def migrate_state_root(
    state_root: Path,
    id_map: dict[str, str],
    alias_map: dict[str, str],
    purged_report: list[dict],
    *,
    apply: bool,
    backup_dir: Path | None = None,
    already_backed_up: bool = False,
) -> dict[str, Any]:
    """Migrate auxiliary `<state-root>` files (read-only preview when `apply=False`)."""
    if state_root.is_symlink():
        raise MigrationError("security", f"refusing symlinked state_root: {state_root}")
    if not state_root.is_dir():
        return {"present": False}

    purged_ids = {p["id"] for p in purged_report}
    purged_aliases = {p["alias"] for p in purged_report if p.get("alias")}

    # Back up all mutable auxiliary targets first when applying (unless run_migration already did).
    if apply and backup_dir is not None and not already_backed_up:
        _backup_state_root(state_root, backup_dir)

    report: dict[str, Any] = {}
    report["hitl/items.jsonl"] = _migrate_hitl_jsonl(
        state_root / "hitl" / "items.jsonl", id_map, alias_map, apply=apply
    )
    report["workflow/runs.db"] = _migrate_runs_sqlite(
        state_root / "workflow" / "runs.db", id_map, alias_map, apply=apply
    )
    report["autopilot/runs.sqlite"] = _migrate_runs_sqlite(
        state_root / "autopilot" / "runs.sqlite", id_map, alias_map, apply=apply
    )
    report["autopilot/runs.jsonl"] = _migrate_jsonl_ref_file(
        state_root / "autopilot" / "runs.jsonl",
        id_map,
        alias_map,
        apply=apply,
        rename_keys={"intake_ref": "work_item_ref", "iteration_ref": "work_item_ref", "issue_ref": "work_item_ref"},
    )
    for fname in ("repro-attempts.json", "prep-attempts.json", "item-failures.json"):
        report[f"autopilot/{fname}"] = _migrate_id_keyed_json(
            state_root / "autopilot" / fname, id_map, alias_map, purged_ids, apply=apply
        )

    reviews_dir = state_root / "autopilot" / "reviews"
    if reviews_dir.is_dir() and not reviews_dir.is_symlink():
        rev_updated = 0
        rev_total = 0
        for rfile in sorted(reviews_dir.glob("*.json")):
            if rfile.is_symlink():
                continue
            rev_total += 1
            try:
                robj = json.loads(rfile.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(robj, dict):
                continue
            ch = False
            for old_k in ("intake_ref", "intake_id", "iteration_ref", "issue_ref"):
                if old_k in robj:
                    val = robj.pop(old_k)
                    if val is not None and not robj.get("work_item_ref"):
                        robj["work_item_ref"] = _remap_ref(val, id_map, alias_map)
                    ch = True
            robj, tree_ch = _remap_json_tree(robj, id_map, alias_map)
            if ch or tree_ch:
                rev_updated += 1
                if apply:
                    _atomic_write_text(rfile, json.dumps(robj, ensure_ascii=False, indent=2) + "\n", mode=0o600)
        report["autopilot/reviews"] = {"present": True, "total_files": rev_total, "updated_files": rev_updated}

    report["stops/index.json"] = _migrate_stops_index(
        state_root / "stops" / "index.json", id_map, alias_map, purged_ids, apply=apply
    )
    report["stops/issues.json"] = _migrate_stops_issues(
        state_root / "stops" / "issues.json", id_map, alias_map, purged_ids, purged_aliases, apply=apply
    )
    report["data/stops/issues.json"] = _migrate_stops_issues(
        state_root / "data" / "stops" / "issues.json", id_map, alias_map, purged_ids, purged_aliases, apply=apply
    )
    report["stops/records.jsonl"] = _migrate_jsonl_ref_file(
        state_root / "stops" / "records.jsonl", id_map, alias_map, apply=apply
    )
    report["data/worktree_bindings.json"] = _migrate_worktree_bindings(
        state_root / "data" / "worktree_bindings.json", id_map, alias_map, apply=apply
    )
    report["research/intake"] = _migrate_research_dir(
        state_root, id_map, alias_map, purged_aliases, purged_ids, apply=apply
    )

    disp_path = state_root / "inputs" / "dispositions.json"
    if disp_path.is_file() and not disp_path.is_symlink():
        try:
            dobj = json.loads(disp_path.read_text(encoding="utf-8"))
            new_dobj, dch = _remap_json_tree(dobj, id_map, alias_map)
            if apply and dch:
                _atomic_write_text(disp_path, json.dumps(new_dobj, ensure_ascii=False, indent=2) + "\n", mode=0o600)
            report["inputs/dispositions.json"] = {"present": True, "changed": dch}
        except (OSError, ValueError):
            report["inputs/dispositions.json"] = {"present": True, "skipped": "invalid json"}

    inputs_dir = state_root / "inputs"
    if inputs_dir.is_dir() and not inputs_dir.is_symlink():
        inp_res = {}
        for p in sorted(inputs_dir.glob("*.jsonl")):
            inp_res[p.name] = _migrate_jsonl_ref_file(
                p,
                id_map,
                alias_map,
                apply=apply,
                rename_keys={"intake_id": "work_item_id", "intake_ref": "work_item_ref"},
            )
        if inp_res:
            report["inputs/*.jsonl"] = inp_res

    cb_dir = state_root / "callbacks"
    if cb_dir.is_dir() and not cb_dir.is_symlink():
        cb_res = {}
        for p in sorted(cb_dir.glob("*.jsonl")):
            cb_res[p.name] = _migrate_jsonl_ref_file(
                p,
                id_map,
                alias_map,
                apply=apply,
                rename_keys={"intake_id": "work_item_id", "iteration_id": "work_item_id"},
            )
        if cb_res:
            report["callbacks/*.jsonl"] = cb_res

    return report


def _write_exports(
    db,
    *,
    export_user: Path | None,
    export_project_dir: Path | None,
) -> dict[str, Any]:
    written: dict[str, Any] = {}
    with db.tx():
        if export_user is not None:
            sel = ops.selector(db, "user")
            lines = [
                json.dumps(x, ensure_ascii=False, sort_keys=True)
                for x in ops.export_lines(db, include_private=True, select=sel, stable=True)
            ]
            changed = _atomic_write_text(export_user, "\n".join(lines) + "\n")
            written["user"] = {"path": str(export_user), "lines": len(lines), "changed": changed}
        if export_project_dir is not None:
            proj_written: dict[str, Any] = {}
            for slug in ops.project_slugs(db):
                sel = ops.selector(db, "project", slug)
                lines = [
                    json.dumps(x, ensure_ascii=False, sort_keys=True)
                    for x in ops.export_lines(db, include_private=False, select=sel, stable=True)
                ]
                out_path = export_project_dir / slug / "records.loome.jsonl"
                changed = _atomic_write_text(out_path, "\n".join(lines) + "\n")
                proj_written[slug] = {"path": str(out_path), "lines": len(lines), "changed": changed}
            written["projects"] = proj_written
    return written


def run_migration(
    db_path: Path,
    *,
    state_root: Path | None = None,
    export_user: Path | None = None,
    export_project_dir: Path | None = None,
    purge_projects: list[str] | tuple[str, ...] | set[str] = (),
    apply: bool = False,
    backup_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute dry-run or atomic hard-cut migration and return structured report."""
    db_path = Path(db_path).expanduser()
    if apply and backup_dir is None:
        raise MigrationError("usage", "--apply requires explicit --backup-dir <dir>")
    if db_path.is_symlink():
        raise MigrationError("security", f"refusing symlinked --db: {db_path}")

    adapter = _load_sqlite_adapter()
    legacy = _read_legacy_db(db_path)
    device_id = legacy["meta"].get("device") or f"dev-{uuid.uuid4()}"
    purge_set = {p for p in purge_projects if p}

    legacy_kind_counts = Counter(r["kind"] for r in legacy["records"].values())
    legacy_active_links = len(_active_link_events(legacy["link_events"]))

    if not apply:
        with tempfile.TemporaryDirectory(prefix="loome-wi-dryrun-") as tmpdir:
            tmp_db_path = Path(tmpdir) / "migrated.db"
            dst_db = adapter.init(tmp_db_path, device_id)
            try:
                plan = build_migrated_store(legacy, dst_db, purge_projects=purge_set)
                verify = verify_migrated_store(
                    dst_db,
                    adapter,
                    legacy_expectations=plan["legacy_expectations"],
                    purged_ids=set(plan["purged_ids"]),
                    purge_projects=purge_set,
                    legacy_ids=set(plan["id_map"]),
                    legacy_aliases=set(plan["alias_map"]),
                )
            finally:
                dst_db.close()

        state_report = (
            migrate_state_root(
                Path(state_root).expanduser(),
                plan["id_map"],
                plan["alias_map"],
                plan["purged"],
                apply=False,
            )
            if state_root
            else None
        )
        return {
            "schema": 1,
            "ok": verify["passed"],
            "mode": "dry-run",
            "db": str(db_path),
            "purge_projects": sorted(purge_set),
            "legacy_summary": {
                "total_records": len(legacy["records"]),
                "kind_counts": dict(legacy_kind_counts),
                "active_links": legacy_active_links,
            },
            "migration": {
                "counts": plan["counts"],
                "link_stats": plan["link_stats"],
                "purged": plan["purged"],
                "id_map_size": len(plan["id_map"]),
                "feedback_map_size": len(plan["feedback_map"]),
                "warnings": plan["warnings"],
            },
            "verification": verify,
            "state_root": state_report,
        }

    # --apply path: back up ALL targets first (WAL-safe SQLite + exports + state_root), build
    # temp DB, verify ALL invariants, atomically replace loome.db (+ clean stale -wal/-shm),
    # and only then write exports and migrate <state-root>.
    bdir = Path(backup_dir).expanduser()
    if bdir.is_symlink():
        raise MigrationError("security", f"refusing symlinked --backup-dir: {bdir}")
    bdir.mkdir(parents=True, exist_ok=True)
    export_user_path = Path(export_user).expanduser() if export_user else None
    export_proj_path = Path(export_project_dir).expanduser() if export_project_dir else None
    state_root_path = Path(state_root).expanduser() if state_root else None

    _backup_sqlite(db_path, bdir / db_path.name)
    _backup_exports(export_user_path, export_proj_path, bdir)
    if state_root_path is not None:
        _backup_state_root(state_root_path, bdir)

    fd, tmp_name = tempfile.mkstemp(prefix=f".{db_path.name}.migrate.", suffix=".tmp", dir=str(db_path.parent))
    os.close(fd)
    tmp_db_path = Path(tmp_name)
    tmp_db_path.unlink(missing_ok=True)

    dst_db = None
    try:
        dst_db = adapter.init(tmp_db_path, device_id)
        plan = build_migrated_store(legacy, dst_db, purge_projects=purge_set)
        verify = verify_migrated_store(
            dst_db,
            adapter,
            legacy_expectations=plan["legacy_expectations"],
            purged_ids=set(plan["purged_ids"]),
            purge_projects=purge_set,
            legacy_ids=set(plan["id_map"]),
            legacy_aliases=set(plan["alias_map"]),
        )
        if not verify["passed"]:
            dst_db.close()
            dst_db = None
            tmp_db_path.unlink(missing_ok=True)
            raise MigrationError(
                "invariant_failed",
                f"post-migration verification failed with {len(verify['errors'])} error(s); target DB untouched",
                verification=verify,
                warnings=plan["warnings"],
            )

        dst_db.close()
        dst_db = None

        # Persist authoritative id_map.json into backup_dir.
        id_map_payload = {
            "schema": 1,
            "at": model.now(),
            "source_db": str(db_path),
            "purge_projects": sorted(purge_set),
            "id_map": plan["id_map"],
            "alias_map": plan["alias_map"],
            "feedback_map": plan["feedback_map"],
            "purged": plan["purged"],
        }
        id_map_path = bdir / "id_map.json"
        _atomic_write_text(
            id_map_path,
            json.dumps(id_map_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            mode=0o600,
        )

        # Atomic replacement of target loome.db, then clean any stale WAL/SHM sidecars.
        if db_path.is_symlink():
            raise MigrationError("security", f"refusing to overwrite symlinked --db: {db_path}")
        os.replace(tmp_db_path, db_path)
        for suffix in ("-wal", "-shm"):
            sidecar = db_path.with_name(db_path.name + suffix)
            if sidecar.exists() and not sidecar.is_symlink():
                sidecar.unlink(missing_ok=True)
    except BaseException:
        if dst_db is not None:
            dst_db.close()
        tmp_db_path.unlink(missing_ok=True)
        raise

    # Write exports only AFTER loome.db has been atomically replaced so a failure mid-export
    # never leaves exports ahead of an unmigrated loome.db.
    exports_report: dict[str, Any] = {}
    if export_user_path is not None or export_proj_path is not None:
        live_db = adapter.open_store(db_path)
        try:
            exports_report = _write_exports(
                live_db,
                export_user=export_user_path,
                export_project_dir=export_proj_path,
            )
        finally:
            live_db.close()

    state_report = (
        migrate_state_root(
            state_root_path,
            plan["id_map"],
            plan["alias_map"],
            plan["purged"],
            apply=True,
            backup_dir=bdir,
            already_backed_up=True,
        )
        if state_root_path is not None
        else None
    )

    return {
        "schema": 1,
        "ok": True,
        "mode": "apply",
        "db": str(db_path),
        "backup_dir": str(bdir),
        "id_map_path": str(id_map_path),
        "purge_projects": sorted(purge_set),
        "legacy_summary": {
            "total_records": len(legacy["records"]),
            "kind_counts": dict(legacy_kind_counts),
            "active_links": legacy_active_links,
        },
        "migration": {
            "counts": plan["counts"],
            "link_stats": plan["link_stats"],
            "purged": plan["purged"],
            "id_map_size": len(plan["id_map"]),
            "feedback_map_size": len(plan["feedback_map"]),
            "warnings": plan["warnings"],
        },
        "verification": verify,
        "exports": exports_report,
        "state_root": state_report,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="migrate_work_items",
        description="Hard-cut migration from legacy intake/iteration/task store to Scheme B work_item tree.",
    )
    p.add_argument("--db", required=True, help="path to legacy loome.db SQLite store")
    p.add_argument("--state-root", help="optional <state-root> directory containing auxiliary state files")
    p.add_argument("--export-user", help="optional output path for migrated --user JSONL export")
    p.add_argument(
        "--export-project-dir",
        help="optional output directory for per-project <slug>/records.loome.jsonl exports",
    )
    p.add_argument(
        "--purge-project",
        action="append",
        dest="purge_projects",
        help="project slug to purge along with its links (repeatable; defaults to team-x unless --no-purge)",
    )
    p.add_argument(
        "--no-purge",
        action="store_true",
        help="do not purge any project (overrides default team-x purge)",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="safe preview without modifying any files (default when --apply is omitted)",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="apply migration atomically after backing up and passing all invariant checks",
    )
    p.add_argument(
        "--backup-dir",
        help="required with --apply: directory to store pre-migration backup and id_map.json",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.no_purge:
        purge_projects: list[str] = []
    elif args.purge_projects is None:
        purge_projects = ["team-x"]
    else:
        purge_projects = [p for p in args.purge_projects if p]

    try:
        report = run_migration(
            Path(args.db),
            state_root=Path(args.state_root) if args.state_root else None,
            export_user=Path(args.export_user) if args.export_user else None,
            export_project_dir=Path(args.export_project_dir) if args.export_project_dir else None,
            purge_projects=purge_projects,
            apply=bool(args.apply),
            backup_dir=Path(args.backup_dir) if args.backup_dir else None,
        )
    except MigrationError as exc:
        err = {"schema": 1, "ok": False, "error": {"code": exc.code, "message": str(exc), **exc.extra}}
        sys.stdout.write(json.dumps(err, ensure_ascii=False, indent=2) + "\n")
        return 2 if exc.code == "usage" else 1

    sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
