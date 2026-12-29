"""Deterministic decision recorder and batch labeler.

Copies `user_words` strictly from `<state-root>/capture/ledger.jsonl` by
ledger ID so quotes are never paraphrased by a model. Also applies an
approved batch of (type, scope, repos) labels to decision records and appends
a missing quote to one. loome's own decisions are store records of project
`loome` (scope=loome).

Tool-agnostic; Python standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
for p in (HERE, LOOME_ROOT / "core" / "store"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import ledger as ledger_mod  # noqa: E402
import model as store_model  # noqa: E402
import ops as store_ops  # noqa: E402

DECISION_TYPES = store_model.DECISION_TYPES
DECISION_SCOPES = store_model.DECISION_SCOPES
DECISION_ORIGINS = store_model.DECISION_ORIGINS
LOOME_PROJECT = "loome"
CENTRAL_NOTE = ("NOTE: this loome decision stays on this machine until a central place is set up "
                "(`loome sync --central-from <workspace repo>`); it is not yet in the workspace repo's "
                ".loome/projects/loome/records.loome.jsonl")


def central_holds_loome(state_root: Path) -> bool:
    """Whether this machine has a central repo that already has the `loome` project's records directory."""
    try:
        env = json.loads((state_root / "environment.json").read_text(encoding="utf-8"))
        central = Path(env["central_dir"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return (central / ".git").exists() and (central / ".loome" / "projects" / LOOME_PROJECT).is_dir()


class RecordError(ValueError):
    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


def lookup_ledger_entries(state_root: Path, ledger_ids: list[str]) -> list[dict]:
    if not ledger_ids:
        raise RecordError("at least one --ledger-id is required", "usage")
    entries = ledger_mod.read_entries(state_root, max_age_days=None)
    by_id = {e["id"]: e for e in entries}
    found = []
    missing = []
    for lid in ledger_ids:
        if lid in by_id:
            found.append(by_id[lid])
        else:
            missing.append(lid)
    if missing:
        raise RecordError(f"ledger id(s) not found in {ledger_mod.ledger_path(state_root)}: "
                          + ", ".join(missing), "not_found")
    return found


def verbatim_from_entries(entries: list[dict]) -> str:
    """Copy exact user text from ledger entries without paraphrasing."""
    parts = [e.get("text", "") for e in entries]
    if not any(p.strip() for p in parts):
        raise RecordError("selected ledger entry has empty text", "invalid")
    return "\n\n".join(parts)


def _source_from_entries(entries: list[dict]) -> dict:
    first = entries[0]
    src = {
        "host": first.get("host") or "unknown",
        "session_id": first.get("session_id") or "",
        "turn_id": first.get("turn_id") or "",
        "ts": first.get("ts") or "",
        "ledger_id": first["id"],
    }
    if len(entries) > 1:
        src["ledger_ids"] = [e["id"] for e in entries]
    return src


def _open_store(db_path: Path):
    import loome_data  # noqa: PLC0415
    mod = loome_data.load_adapter()
    if not db_path.is_file():
        import uuid  # noqa: PLC0415
        return mod.init(db_path, f"dev-{uuid.uuid4()}")
    return mod.open_store(db_path)


def _sanitize_actor_slug(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw.strip()).strip(".-_")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = re.sub(r"^[^A-Za-z0-9]+", "", cleaned)
    return cleaned[:64]


def _git_config_value(key: str, cwd: Path | None = None) -> str:
    cmd = ["git"]
    if cwd is not None:
        cmd += ["-C", str(cwd)]
    cmd += ["config", "--get", key]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    except OSError:
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def default_human_decided_by(cwd: Path | None = None) -> str:
    """Resolve a structured `human:<slug>` actor from git identity or environment."""
    email = _git_config_value("user.email", cwd=cwd)
    if email and "@" in email:
        slug = _sanitize_actor_slug(email.split("@", 1)[0])
        if slug:
            return f"human:{slug}"
    name = _git_config_value("user.name", cwd=cwd)
    if name:
        slug = _sanitize_actor_slug(name)
        if slug:
            return f"human:{slug}"
    env_user = os.environ.get("USER") or os.environ.get("USERNAME") or ""
    if env_user:
        slug = _sanitize_actor_slug(env_user)
        if slug:
            return f"human:{slug}"
    return "human:user"


def normalize_decided_by(decided_by: str | None, *, cwd: Path | None = None) -> str:
    """Normalize and validate `decided_by` into `human:<slug>`, `agent:<role>`, or `legacy:unattributed`."""
    if decided_by is None:
        return default_human_decided_by(cwd=cwd)
    if not isinstance(decided_by, str):
        raise RecordError(f"decided_by must be a string, got {type(decided_by).__name__}")
    raw = decided_by.strip()
    # Treat empty or the legacy CLI default ("user") as "resolve current human slug".
    if raw in ("", "user"):
        return default_human_decided_by(cwd=cwd)
    try:
        return store_model.validate_decided_by(raw)
    except store_model.ModelError as exc:
        raise RecordError(str(exc), exc.code) from exc


def audit_decided_by(db, *, project: str | None = None) -> dict:
    """Inspect decision records in an open store and report missing or invalid `decided_by`."""
    checked = 0
    decided_checked = 0
    attributed = 0
    missing: list[dict] = []
    invalid: list[dict] = []
    for rec in db.records("decision"):
        data = store_ops.head_data(db, rec)
        if project and project != data.get("project") and project not in data.get("projects", []):
            continue
        checked += 1
        status = data.get("status")
        actor = data.get("decided_by")
        if actor is not None and not store_model.is_valid_decided_by(actor):
            invalid.append({
                "id": rec["id"],
                "alias": rec["alias"],
                "title": data.get("title"),
                "status": status,
                "decided_by": actor,
            })
            if status == "decided":
                decided_checked += 1
            continue
        if status == "decided":
            decided_checked += 1
            if actor:
                attributed += 1
            else:
                missing.append({
                    "id": rec["id"],
                    "alias": rec["alias"],
                    "title": data.get("title"),
                    "status": status,
                })
    return {
        "project": project,
        "checked": checked,
        "decided_checked": decided_checked,
        "attributed": attributed,
        "missing": missing,
        "invalid": invalid,
        "clean": not missing and not invalid,
    }


def backfill_decided_by(
    db_path: Path,
    *,
    project: str | None = None,
    dry_run: bool = True,
) -> dict:
    """Non-destructively backfill `decided` decisions lacking `decided_by` to `legacy:unattributed`.

    Supports both SQLite `.db` stores and `.loome.jsonl` exports. Defaults to `dry_run=True`.
    """
    import loome_data  # noqa: PLC0415

    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        raise RecordError(f"store file not found: {path}", "not_found")

    adapter = loome_data.load_adapter()
    is_export = not adapter.is_store_file(path)
    db = (loome_data.load_export(adapter, path) if is_export
          else adapter.open_store(path, readonly=dry_run))
    try:
        with db.tx(dry_run=dry_run):
            audit = audit_decided_by(db, project=project)
            updated_ids: list[str] = []
            skipped_conflicts: list[str] = []
            for item in audit["missing"]:
                ident = item["id"]
                if db.conflicts(ident):
                    skipped_conflicts.append(ident)
                    continue
                if not dry_run:
                    store_ops.update(db, ident, {"decided_by": store_model.LEGACY_UNATTRIBUTED}, None)
                updated_ids.append(ident)
        if is_export and not dry_run and updated_ids:
            loome_data.write_export(db, path)
        return {
            **audit,
            "dry_run": dry_run,
            "updated": len(updated_ids),
            "updated_ids": updated_ids,
            "skipped_conflicts": skipped_conflicts,
            "backfill_value": store_model.LEGACY_UNATTRIBUTED,
        }
    finally:
        if hasattr(db, "close"):
            db.close()


def record_to_store(
    state_root: Path,
    db_path: Path,
    *,
    ledger_ids: list[str],
    decision_type: str,
    decision_scope: str,
    title: str,
    decision: str,
    question: str | None = None,
    recommendation: str | None = None,
    project: str | None = None,
    repos: list[str] | None = None,
    decided_by: str | None = None,
    decision_origin: str | None = None,
    links: list[tuple[str, str]] | None = None,
    dry_run: bool = False,
) -> dict:
    """Record a confirmed decision into the data store, copying user_words from the ledger."""
    if decision_type not in DECISION_TYPES:
        raise RecordError(f"type must be one of {', '.join(DECISION_TYPES)}")
    if decision_scope not in DECISION_SCOPES:
        raise RecordError(f"scope must be one of {', '.join(DECISION_SCOPES)}")
    if decision_origin is not None and decision_origin not in DECISION_ORIGINS:
        raise RecordError(f"origin must be one of {', '.join(DECISION_ORIGINS)}")
    if not title or not title.strip():
        raise RecordError("title must be non-empty")
    actor = normalize_decided_by(decided_by)
    entries = lookup_ledger_entries(state_root, ledger_ids)
    quote = verbatim_from_entries(entries)
    source = _source_from_entries(entries)
    decided_at = (entries[-1].get("ts") or ledger_mod.iso_now())[:10]

    data: dict = {
        "title": title.strip(),
        "status": "decided",
        "type": decision_type,
        "scope": decision_scope,
        "decision": decision.strip(),
        "decided_by": actor,
        "decided_at": decided_at,
        "user_words": quote,
        "source": source,
    }
    if question:
        data["question"] = question.strip()
    if recommendation:
        data["recommendation"] = recommendation.strip()
    if decision_origin is not None:
        data["decision_origin"] = decision_origin
    notes: list[str] = []
    if decision_scope == "loome":
        if project and project != LOOME_PROJECT:
            notes.append(f"--project {project} was replaced by {LOOME_PROJECT}: scope=loome records belong to project loome")
        data["project"] = LOOME_PROJECT
        if not central_holds_loome(state_root):
            notes.append(CENTRAL_NOTE)
    elif project and decision_scope == "project":
        data["project"] = project
    if repos:
        data["repos"] = list(dict.fromkeys(repos))

    try:
        data = store_model.validate("decision", data, require_decided_by=True)
    except store_model.ModelError as exc:
        raise RecordError(str(exc), exc.code) from exc

    # Deterministic idempotency key so re-running the same confirmed item does not duplicate.
    op_seed = json.dumps({"ledger_ids": ledger_ids, "title": data["title"], "scope": decision_scope},
                         ensure_ascii=False, sort_keys=True)
    op_id = "caprec-" + hashlib.sha256(op_seed.encode("utf-8")).hexdigest()[:16]

    if dry_run:
        return {"dry_run": True, "target": "store", "data": data, "links": links or [], "notes": notes}

    db = _open_store(db_path)
    created_links = []
    try:
        with db.tx():
            res = store_ops.add(db, "decision", data, op_id=op_id)
            rec = res["record"]
            for rel, dst in links or []:
                created_links.append(store_ops.link(db, rec["id"], rel, dst))
    finally:
        if hasattr(db, "close"):
            db.close()
    ref = rec.get("number") or rec["alias"]
    prop_links = [(rel, dst) for rel, dst in (links or []) if rel in ("supersedes", "revises")]
    if prop_links:
        try:
            dw = str(LOOME_ROOT / "core" / "delivery-workflow")
            if dw not in sys.path:
                sys.path.insert(0, dw)
            import data as dw_data  # noqa: PLC0415
            import stale_guardrails  # noqa: PLC0415
            dw_db = dw_data.Data(str(db_path), no_sync=True)
            for rel, dst in prop_links:
                stale_guardrails.propagate_from_data_write(
                    dw_db, op="link", ref=rec["id"], rel=rel, dst=dst,
                )
        except Exception:  # noqa: BLE001 - propagation never breaks decision recording
            pass
    ledger_mod.mark_reviewed(state_root, ledger_ids, recorded_ref=ref)
    if not res.get("replayed"):
        ledger_mod.update_metrics(state_root, proposed=1, accepted=1)
    return {"target": "store", "record": rec, "replayed": bool(res.get("replayed")),
            "links": created_links, "notes": notes}


def append_verbatim(state_root: Path, db_path: Path, *, ref: str, ledger_ids: list[str],
                    dry_run: bool = False) -> dict:
    """Append a ledger quote (copied by ID) to an existing decision record's `user_words`."""
    quote = verbatim_from_entries(lookup_ledger_entries(state_root, ledger_ids))
    db = _open_store(db_path)
    try:
        with db.tx():
            ident = store_ops.resolve(db, ref)
            rec = db.get_record(ident)
            if rec["kind"] != "decision":
                raise RecordError(f"{ref} is a {rec['kind']} record, not a decision", "invalid")
            have = (store_ops.head_data(db, rec).get("user_words") or "").strip()
            if quote in have:
                return {"target": "store", "mode": "append-verbatim", "id": ident, "changed": False}
            words = f"{have}\n\n{quote}" if have else quote
            if dry_run:
                return {"dry_run": True, "target": "store", "mode": "append-verbatim", "id": ident,
                        "user_words": words}
            store_ops.update(db, ident, {"user_words": words}, None)
    finally:
        if hasattr(db, "close"):
            db.close()
    ledger_mod.mark_reviewed(state_root, ledger_ids, recorded_ref=ref)
    ledger_mod.update_metrics(state_root, proposed=1, accepted=1)
    return {"target": "store", "mode": "append-verbatim", "id": ident, "changed": True}


def apply_labels(db_path: Path, manifest: list[dict], *, dry_run: bool = False) -> dict:
    """Apply an approved batch of (type, scope, repos) labels to decision records.

    Each item names the record by `ref` (ID, alias or number) or by `heading` (the record's
    `legacy_heading` or `title`, within project `loome`).
    """
    if not isinstance(manifest, list) or not manifest:
        raise RecordError("manifest must be a non-empty JSON list", "usage")
    wanted = []
    for i, item in enumerate(manifest):
        if not isinstance(item, dict):
            raise RecordError(f"manifest[{i}] must be an object")
        ref, heading = item.get("ref"), item.get("heading")
        repos = item.get("repos") or []
        if not (isinstance(ref, str) and ref.strip()) and not (isinstance(heading, str) and heading.strip()):
            raise RecordError(f"manifest[{i}] needs ref or heading")
        if item.get("type") not in DECISION_TYPES:
            raise RecordError(f"manifest[{i}] invalid type {item.get('type')!r}")
        if item.get("scope") not in DECISION_SCOPES:
            raise RecordError(f"manifest[{i}] invalid scope {item.get('scope')!r}")
        if not isinstance(repos, list) or not all(isinstance(r, str) for r in repos):
            raise RecordError(f"manifest[{i}] repos must be a list of strings")
        wanted.append((item, (ref or "").strip(), (heading or "").strip()))

    matched = updated = unchanged = 0
    missing: list[str] = []
    refused: list[str] = []
    db = _open_store(db_path)
    try:
        with db.tx():
            loome = store_ops.query(db, kind="decision", project=LOOME_PROJECT)
            for item, ref, heading in wanted:
                if ref:
                    try:
                        ident = store_ops.resolve(db, ref)
                    except store_model.ModelError:
                        missing.append(ref)
                        continue
                else:
                    hits = [r for r in loome
                            if heading in (r["data"].get("legacy_heading"), r["data"].get("title"))]
                    if len(hits) != 1:
                        missing.append(f"{heading} ({len(hits)} matches)")
                        continue
                    ident = hits[0]["id"]
                rec = db.get_record(ident)
                cur = store_ops.head_data(db, rec)
                if rec["kind"] != "decision":
                    refused.append(f"{ref or heading}: a {rec['kind']} record, not a decision")
                    continue
                if ref and cur.get("project") != LOOME_PROJECT:
                    refused.append(f"{ref}: not a project=loome decision")
                    continue
                if item["scope"] != "loome" and (cur.get("scope") == "loome" or cur.get("project") == LOOME_PROJECT):
                    refused.append(f"{ref or heading}: moving a loome decision to scope={item['scope']} needs a target "
                                   "project; not supported here")
                    continue
                matched += 1
                want = {"type": item["type"], "scope": item["scope"]}
                if item["scope"] == "loome":
                    want["project"] = LOOME_PROJECT
                repos = list(dict.fromkeys(item.get("repos") or []))
                if repos:
                    want["repos"] = repos
                if all(cur.get(k) == v for k, v in want.items()):
                    unchanged += 1
                    continue
                if not dry_run:
                    store_ops.update(db, ident, want, None)
                updated += 1
    finally:
        if hasattr(db, "close"):
            db.close()
    return {"dry_run": dry_run, "matched": matched, "updated": updated, "unchanged": unchanged,
            "missing": missing, "refused": refused}
