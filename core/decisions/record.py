"""Deterministic decision recorder and batch labeler.

Copies `user_words` strictly from `<state-root>/capture/ledger.jsonl` by
ledger ID so quotes are never paraphrased by a model. Also applies an
approved batch of (type, scope, repos) labels to loome's docs/decisions/.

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
    links: list[tuple[str, str]] | None = None,
    dry_run: bool = False,
) -> dict:
    """Record a confirmed decision into the data store, copying user_words from the ledger."""
    if decision_type not in DECISION_TYPES:
        raise RecordError(f"type must be one of {', '.join(DECISION_TYPES)}")
    if decision_scope not in DECISION_SCOPES:
        raise RecordError(f"scope must be one of {', '.join(DECISION_SCOPES)}")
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
    if project and decision_scope == "project":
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
        return {"dry_run": True, "target": "store", "data": data, "links": links or []}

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
    ledger_mod.mark_reviewed(state_root, ledger_ids, recorded_ref=ref)
    if not res.get("replayed"):
        ledger_mod.update_metrics(state_root, proposed=1, accepted=1)
    return {"target": "store", "record": rec, "replayed": bool(res.get("replayed")),
            "links": created_links}


def format_labels_line(decision_type: str, decision_scope: str, repos: list[str] | None = None) -> str:
    line = f"Labels: type={decision_type}, scope={decision_scope}"
    clean_repos = [r.strip() for r in (repos or []) if r and r.strip()]
    if clean_repos:
        line += f", repos={','.join(clean_repos)}"
    return line


def _blockquote(text: str) -> str:
    out = []
    for ln in text.splitlines():
        out.append(f"> {ln}" if ln.strip() else ">")
    return "\n".join(out)


def _github_anchor(heading: str) -> str:
    # Matches GitHub Markdown heading anchor rules used in docs/decisions.md.
    s = heading.strip().lower()
    s = re.sub(r"[^\w\s\-\u4e00-\u9fff]", "", s)
    s = re.sub(r"\s+", "-", s)
    return s


def _safe_topic_path(decisions_dir: Path, doc_file: str) -> Path:
    if (not isinstance(doc_file, str) or not doc_file.endswith(".md")
            or "/" in doc_file or "\\" in doc_file or doc_file in (".", "..")
            or Path(doc_file).name != doc_file):
        raise RecordError(f"topic filename must be a plain .md name inside docs/decisions/, got {doc_file!r}", "usage")
    topic_path = decisions_dir / doc_file
    if topic_path.is_symlink():
        raise RecordError(f"refusing to write through symlink: {topic_path}", "invalid")
    if topic_path.exists() and topic_path.resolve().parent != decisions_dir.resolve():
        raise RecordError(f"topic path escapes docs/decisions/: {doc_file!r}", "invalid")
    return topic_path


def record_to_loome_doc(
    state_root: Path,
    loome_repo: Path,
    *,
    doc_file: str,
    ledger_ids: list[str],
    decision_type: str | None = None,
    decision_scope: str | None = None,
    title: str | None = None,
    decision: str | None = None,
    repos: list[str] | None = None,
    append_verbatim_heading: str | None = None,
    dry_run: bool = False,
) -> dict:
    """Write a new labeled section + index line, or append missing 用户原话, copying from ledger."""
    loome_repo = loome_repo.expanduser().resolve()
    decisions_dir = loome_repo / "docs" / "decisions"
    index_path = loome_repo / "docs" / "decisions.md"
    if not decisions_dir.is_dir() or not index_path.is_file():
        raise RecordError(f"{loome_repo} does not look like a loome repo (missing docs/decisions/)", "not_found")
    if index_path.is_symlink():
        raise RecordError(f"refusing to write through symlink: {index_path}", "invalid")
    topic_path = _safe_topic_path(decisions_dir, doc_file)
    if not topic_path.is_file():
        raise RecordError(f"topic file not found: {topic_path}", "not_found")

    entries = lookup_ledger_entries(state_root, ledger_ids)
    quote = verbatim_from_entries(entries)
    quoted_block = _blockquote(quote)

    if append_verbatim_heading:
        text = topic_path.read_text(encoding="utf-8")
        marker = f"## {append_verbatim_heading}"
        lines = text.splitlines()
        start = next((i for i, ln in enumerate(lines) if ln.strip() == marker), None)
        if start is None:
            raise RecordError(f"heading {marker!r} not found in {doc_file}", "not_found")
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
        section_text = "\n".join(lines[start:end])
        if quoted_block in section_text:
            return {"target": "loome-doc", "mode": "append-verbatim", "file": str(topic_path),
                    "heading": append_verbatim_heading, "changed": False}
        # Trim trailing blank lines inside the section before appending.
        insert_at = end
        while insert_at > start + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        has_header = any(ln.strip() == "### 用户原话" for ln in lines[start:end])
        addition = ["", quoted_block] if has_header else ["", "### 用户原话", "", quoted_block]
        new_lines = lines[:insert_at] + addition + ([""] if end < len(lines) else []) + lines[end:]
        new_text = "\n".join(new_lines) + "\n"
        if dry_run:
            return {"dry_run": True, "target": "loome-doc", "mode": "append-verbatim",
                    "file": str(topic_path), "heading": append_verbatim_heading, "verbatim": quote}
        topic_path.write_text(new_text, encoding="utf-8")
        ledger_mod.mark_reviewed(state_root, ledger_ids, recorded_ref=f"{doc_file}#{append_verbatim_heading}")
        ledger_mod.update_metrics(state_root, proposed=1, accepted=1)
        return {"target": "loome-doc", "mode": "append-verbatim", "file": str(topic_path),
                "heading": append_verbatim_heading, "changed": True}

    if decision_type not in DECISION_TYPES:
        raise RecordError(f"type must be one of {', '.join(DECISION_TYPES)}")
    if decision_scope not in DECISION_SCOPES:
        raise RecordError(f"scope must be one of {', '.join(DECISION_SCOPES)}")
    if not title or not title.strip() or not decision or not decision.strip():
        raise RecordError("new loome-doc decision requires --title and --decision", "usage")

    date = (entries[-1].get("ts") or ledger_mod.iso_now())[:10]
    heading = f"{date} ({title.strip()})"
    labels_line = format_labels_line(decision_type, decision_scope, repos)
    section = (
        f"## {heading}\n\n"
        f"{labels_line}\n\n"
        f"- {decision.strip()}\n\n"
        f"### 用户原话\n\n"
        f"{quoted_block}\n"
    )
    anchor = _github_anchor(heading)
    index_line = f"- {date} [{decision_type}|{decision_scope}] [{title.strip()}](decisions/{doc_file}#{anchor})"

    if dry_run:
        return {"dry_run": True, "target": "loome-doc", "mode": "new-section",
                "file": str(topic_path), "heading": heading, "index_line": index_line,
                "section": section}

    text = topic_path.read_text(encoding="utf-8")
    if any(ln.strip() == f"## {heading}" for ln in text.splitlines()):
        return {"target": "loome-doc", "mode": "new-section", "file": str(topic_path),
                "heading": heading, "changed": False, "index_updated": False}
    m = re.search(r"(?m)^## ", text)
    if m:
        new_text = text[:m.start()] + section + "\n" + text[m.start():]
    else:
        new_text = text.rstrip() + "\n\n" + section
    topic_path.write_text(new_text, encoding="utf-8")

    idx_text = index_path.read_text(encoding="utf-8")
    im = re.search(r"(?m)^## Index\s*\n+", idx_text)
    index_updated = False
    if im and index_line not in idx_text:
        idx_new = idx_text[:im.end()] + index_line + "\n" + idx_text[im.end():]
        index_path.write_text(idx_new, encoding="utf-8")
        index_updated = True

    ledger_mod.mark_reviewed(state_root, ledger_ids, recorded_ref=f"{doc_file}#{heading}")
    ledger_mod.update_metrics(state_root, proposed=1, accepted=1)
    return {"target": "loome-doc", "mode": "new-section", "file": str(topic_path),
            "heading": heading, "index_line": index_line, "changed": True,
            "index_updated": index_updated}


def apply_labels(loome_repo: Path, manifest: list[dict], *, dry_run: bool = False) -> dict:
    """Apply an approved batch of (type, scope, repos) labels to loome's docs/decisions/."""
    loome_repo = loome_repo.expanduser().resolve()
    decisions_dir = loome_repo / "docs" / "decisions"
    index_path = loome_repo / "docs" / "decisions.md"
    if not decisions_dir.is_dir() or not index_path.is_file():
        raise RecordError(f"{loome_repo} missing docs/decisions/ or docs/decisions.md", "not_found")
    if index_path.is_symlink():
        raise RecordError(f"refusing to write through symlink: {index_path}", "invalid")
    if not isinstance(manifest, list) or not manifest:
        raise RecordError("manifest must be a non-empty JSON list", "usage")

    by_file: dict[str, dict[str, dict]] = {}
    for i, item in enumerate(manifest):
        if not isinstance(item, dict):
            raise RecordError(f"manifest[{i}] must be an object")
        fname = item.get("file")
        heading = item.get("heading")
        dtype = item.get("type")
        dscope = item.get("scope")
        repos = item.get("repos") or []
        if not isinstance(fname, str) or not isinstance(heading, str) or not heading.strip():
            raise RecordError(f"manifest[{i}] needs file and heading")
        _safe_topic_path(decisions_dir, fname)
        if dtype not in DECISION_TYPES:
            raise RecordError(f"manifest[{i}] invalid type {dtype!r}")
        if dscope not in DECISION_SCOPES:
            raise RecordError(f"manifest[{i}] invalid scope {dscope!r}")
        if not isinstance(repos, list) or not all(isinstance(r, str) for r in repos):
            raise RecordError(f"manifest[{i}] repos must be a list of strings")
        by_file.setdefault(fname, {})[heading.strip()] = {
            "type": dtype, "scope": dscope, "repos": repos,
        }

    matched, updated, unchanged = 0, 0, 0
    missing_headings: list[str] = []
    index_updates: dict[tuple[str, str], tuple[str, str]] = {}

    for fname, items in sorted(by_file.items()):
        path = _safe_topic_path(decisions_dir, fname)
        if not path.is_file():
            for h in items:
                missing_headings.append(f"{fname}: {h}")
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        out_lines = []
        seen_in_file: set[str] = set()
        i = 0
        file_changed = False
        while i < len(lines):
            line = lines[i]
            out_lines.append(line)
            if line.startswith("## "):
                heading = line[3:].strip()
                if heading in items:
                    seen_in_file.add(heading)
                    matched += 1
                    spec = items[heading]
                    want_label = format_labels_line(spec["type"], spec["scope"], spec["repos"])
                    index_updates[(fname, _github_anchor(heading))] = (spec["type"], spec["scope"])
                    # Look ahead past blank lines for an existing Labels: line.
                    j = i + 1
                    while j < len(lines) and not lines[j].strip():
                        j += 1
                    if j < len(lines) and lines[j].startswith("Labels:"):
                        if lines[j].strip() == want_label:
                            unchanged += 1
                        else:
                            for k in range(i + 1, j):
                                out_lines.append(lines[k])
                            out_lines.append(want_label)
                            i = j
                            updated += 1
                            file_changed = True
                    else:
                        out_lines.append("")
                        out_lines.append(want_label)
                        if i + 1 < len(lines) and lines[i + 1].strip():
                            out_lines.append("")
                        updated += 1
                        file_changed = True
            i += 1
        for h in items:
            if h not in seen_in_file:
                missing_headings.append(f"{fname}: {h}")
        if file_changed and not dry_run:
            path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

    # Update index lines in docs/decisions.md: `- YYYY-MM-DD [type|scope] [title](decisions/file#anchor)`
    idx_lines = index_path.read_text(encoding="utf-8").splitlines()
    idx_changed = 0
    idx_re = re.compile(r"^(- \d{4}-\d{2}-\d{2}) (?:\[[a-z]+\|[a-z]+\] )?(\[.*?\]\(decisions/([^)#]+)#([^)]+)\))$")
    new_idx_lines = []
    for line in idx_lines:
        m = idx_re.match(line)
        if m:
            prefix, link, fname, anchor = m.groups()
            key = (fname, anchor)
            if key in index_updates:
                dt, ds = index_updates[key]
                wanted = f"{prefix} [{dt}|{ds}] {link}"
                if wanted != line:
                    idx_changed += 1
                    line = wanted
        new_idx_lines.append(line)
    if idx_changed and not dry_run:
        index_path.write_text("\n".join(new_idx_lines) + "\n", encoding="utf-8")

    return {
        "dry_run": dry_run,
        "matched": matched,
        "updated": updated,
        "unchanged": unchanged,
        "index_updated": idx_changed,
        "missing_headings": missing_headings,
    }
