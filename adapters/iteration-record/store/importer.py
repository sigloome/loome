"""Read a workspace that follows the iteration-record convention into importable items.

Pure parsing, Python standard library only; core/store/ops.py does the writes.
Sources:
- project/iterations/<code>-<name>/index.md        -> work_item (type=epic, shared) + child work_items (type=task, shared)
- project/iterations/<code>-*/decisions/decided-*.md -> decisions (D-xx rows)
- local/intake/items/*.json                          -> work_item (visibility=private) + optional private feedback sidecar
- local/requirements/<id>/                           -> work_item per requirement folder (or metadata on a matching one)
- project/repositories.md                            -> repo IDs used to tag decisions that name a repo

Each item: {"key", "kind", "data", "links": [{"rel", "dst_key"} | {"rel", "dst"}]}.
Anything that can't be mapped cleanly is listed in "issues" instead of guessed silently.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

D_ROW = re.compile(r"^\|\s*(D-\d+)\s*\|")
STORY_LINK = re.compile(r"\[([^\]]+)\]\(https://www\.tapd\.cn/\d+/prong/stories/view/(\d+)\)")
ITER_LINK = re.compile(r"https://www\.tapd\.cn/\d+/prong/iterations/[^\s)]*?/(\d+)")
T_ROW = re.compile(r"^\|\s*(T-\d+)\s*\|\s*([^|]+?)\s*\|")
# "被 D-12 取代" / "被 D-496 推翻": the named decision replaces this one ("部分" makes it a revision).
SUPERSEDED_BY = re.compile(r"被\s*((?:D-\d+(?:\s*[、,，和与及]\s*)?)+)\s*(部分)?\s*(?:取代|推翻)")
# "取代 D-03" / "推翻 D-494" replace the named decisions; "取代 D-144 中…" or "部分取代" only revise them.
SUPERSEDES = re.compile(r"(部分)?(?:取代|推翻)\s*((?:D-\d+(?:\s*[、,，和与及]\s*)?)+)(\s*(?:中|里|的|第|前半|后半))?")
REVISES = re.compile(r"修订\s*((?:D-\d+(?:\s*[、,，和与及]\s*)?)+)")
OVERTURN_WORD = re.compile(r"推翻|作废")
D_REF = re.compile(r"D-\d+")
T_REF = re.compile(r"(?<![A-Za-z0-9])T-\d+")
REPO_ROW = re.compile(r"^\|\s*\[([\w.-]+)/([\w.-]+)\]\(")
TYPE_PREFIX = re.compile(r"^\s*\[(product|technical|process)\]\s*", re.I)
VALID_TYPES = ("product", "technical", "process")
VALID_WORK_ITEM_TYPES = ("epic", "feature", "bug", "improvement", "chore", "task")
PRIVATE_FEEDBACK_FIELDS = ("channel_origin", "reports", "prep", "callbacks", "rule_match", "repro_attempt")
LEGACY_STATE_MAP = {
    "new": "intake",
    "intake": "intake",
    "needs_info": "needs_info",
    "deferred": "deferred",
    "accepted": "ready",
    "draft": "ready",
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


def _split_row(line: str) -> list[str]:
    body = line.strip()
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|"):
        body = body[:-1]
    return [c.strip() for c in body.split("|")]


def _norm_d(ref: str) -> str:
    """D-1, D-01 and D-001 name the same decision."""
    return f"D-{int(ref[2:]):02d}"


def _title(md: Path) -> str:
    for line in md.read_text(encoding="utf-8").splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return md.parent.name


def repo_ids(root: Path) -> list[str]:
    reg = root / "project" / "repositories.md"
    if not reg.is_file():
        return []
    out = []
    for line in reg.read_text(encoding="utf-8").splitlines():
        m = REPO_ROW.match(line)
        if m and m.group(2) not in out:
            out.append(m.group(2))
    return out


def _mentioned_repos(text: str, repos: list[str]) -> list[str]:
    found = []
    for r in repos:
        if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(r)}(?![A-Za-z0-9_-])", text):
            found.append(r)
    return found


def read(root: Path, project: str) -> dict:
    root = root.resolve()
    items, issues = [], []
    repos = repo_ids(root)
    iter_dir = root / "project" / "iterations"
    iteration_by_story: dict[str, str] = {}

    for d in sorted(p for p in iter_dir.glob("*") if (p / "index.md").is_file()) if iter_dir.is_dir() else []:
        code = d.name.split("-", 1)[0]
        index = d / "index.md"
        text = index.read_text(encoding="utf-8")
        it_key = f"work_item:{code}"
        it_data = {"title": _title(index), "type": "epic", "visibility": "shared", "project": project,
                   "legacy": [code, d.name], "source": str(index.relative_to(root))}
        m = ITER_LINK.search(text)
        if m:
            it_data["tapd_iteration"] = m.group(1)
        stories = []
        for _, sid in STORY_LINK.findall(text):
            if sid not in stories:
                stories.append(sid)
        # The first story linked is the parent PRD; the table rows are its child requirements.
        parent = stories[0] if stories else None
        if parent:
            it_data["tapd_story"] = parent
            iteration_by_story[parent] = it_key
        # Status is not in the source; it is only set when the record is first created.
        items.append({"key": it_key, "kind": "work_item", "data": it_data, "links": [],
                      "create_only": {"status": "in_progress"},
                      "create_note": "work_item status is not in the source; set to in_progress"})
        seen_story = set()
        for line in text.splitlines():
            if not line.startswith("| ["):
                continue
            for name, sid in STORY_LINK.findall(line):
                if sid == parent or sid in seen_story:
                    continue
                seen_story.add(sid)
                items.append({"key": f"work_item:tapd:{sid}", "kind": "work_item",
                              "data": {"title": name, "type": "task", "visibility": "shared",
                                       "project": project, "parent_key": it_key,
                                       "legacy": [f"tapd:{sid}"], "tapd_story": sid},
                              "links": [], "create_only": {"status": "ready"}})
        for line in text.splitlines():
            m = T_ROW.match(line)
            if m:
                tkey = f"work_item:{code}/{m.group(1)}"
                cells = _split_row(line)
                items.append({"key": tkey, "kind": "work_item",
                              "data": {"title": f"{m.group(1)} {m.group(2)}", "type": "task",
                                       "visibility": "shared", "project": project,
                                       "parent_key": it_key, "legacy": [f"{code}/{m.group(1)}"],
                                       "body": " | ".join(cells[2:]), "task_type": "tech-design"},
                              "links": [], "create_only": {"status": "ready"}})
        items.extend(_decisions(root, d, code, it_key, project, repos, issues))

    items.extend(_intake(root, project, iteration_by_story, issues))
    items.extend(_requirements(root, project, iteration_by_story, issues))
    return {"items": items, "issues": issues}


def _decisions(root, d, code, it_key, project, repos, issues):
    out = []
    seen: dict[str, int] = {}  # decision key -> rows of this iteration that already used it
    files = sorted((d / "decisions").glob("decided-*.md")) if (d / "decisions").is_dir() else []
    for f in files:
        rel = str(f.relative_to(root))
        previous_title = None  # "同上" refers to the row above in the same file
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if not D_ROW.match(line):
                continue
            cells = _split_row(line)
            if len(cells) not in (5, 6):
                issues.append({"source": f"{rel}:{n}", "reason": f"expected 5 columns (or 6 with type), found {len(cells)}",
                               "text": line[:120]})
                continue
            if len(cells) == 6:
                ref, date, question, words, status, raw_type = cells
            else:
                ref, date, question, words, status = cells
                raw_type = ""
            dec_type = raw_type.strip().lower() if raw_type.strip().lower() in VALID_TYPES else None
            if dec_type is None:
                tm = TYPE_PREFIX.match(status)
                if tm:
                    dec_type = tm.group(1).lower()
            dnum = _norm_d(ref)
            base_key = f"decision:{code}/{dnum}"
            # The key this row gets if it is kept: the second and later rows sharing a number
            # take an order-based suffix (see below), so issues name the record the row becomes.
            k = seen.get(base_key, 0) + 1
            key = base_key if k == 1 else f"{base_key}#{k}"
            title = question
            if question.startswith("同上"):
                rest = question[2:].lstrip("：:，, ").strip()
                if rest:
                    title = rest
                    issues.append({"source": f"{rel}:{n}", "key": key, "reason": "同上 with its own text; "
                                   "title kept, context belongs to the previous row", "text": question[:80]})
                else:
                    title = previous_title or question
                    issues.append({"source": f"{rel}:{n}", "key": key, "reason": "同上 with no text; "
                                   "title copied from the previous row", "text": question[:80]})
            if not title:
                # A skipped row makes no record, so the issue names the number rather than a key.
                issues.append({"source": f"{rel}:{n}", "reason": f"{dnum}: empty question; skipped"})
                continue
            previous_title = title
            seen[base_key] = k
            if k > 1:
                # Two rows share a number. Keep both under distinct, order-based keys so each import
                # maps every row to the same record; renumbering stays the user's choice. Links
                # written against the number resolve to the first row; a lookup by the shared
                # number is ambiguous until the user renumbers. Rows inserted or reordered above
                # a duplicate swap which record each one maps to.
                issues.append({"source": f"{rel}:{n}", "key": key, "reason":
                               f"{dnum} is used by more than one row; kept as separate records "
                               "(lookup by that number is ambiguous), renumber by hand",
                               "text": question[:80]})
            body = f"{words}\n\n状态：{status}"
            data = {"title": title, "question": title, "project": project, "date": date, "body": body,
                    "words": words, "status_text": status,
                    "status": "decided" if ("已决定" in status or "取代" in status) else "proposed",
                    "legacy": [f"{code}/{dnum}", f"{code}/{ref}"] if ref != dnum else [f"{code}/{dnum}"],
                    "source": f"{rel}:{n}"}
            if words:
                data["decision"] = words
            if dec_type:
                data["type"] = dec_type
                data["scope"] = "project"
            mentioned = _mentioned_repos(" ".join(cells), repos)
            if mentioned:
                data["repos"] = mentioned
            links = [{"rel": "applies_to", "dst_key": it_key}]
            text = " ".join(cells[2:])
            matched = False
            for m in SUPERSEDED_BY.finditer(status):
                matched = True
                rel_by = "revised_by" if m.group(2) else "superseded_by"
                for r in D_REF.findall(m.group(1)):
                    links.append({"rel": rel_by, "dst_key": f"decision:{code}/{_norm_d(r)}"})
            for m in SUPERSEDES.finditer(status):
                matched = True
                partial = bool(m.group(1) or m.group(3))
                for r in D_REF.findall(m.group(2)):
                    links.append({"rel": "revises" if partial else "supersedes",
                                  "dst_key": f"decision:{code}/{_norm_d(r)}"})
            if OVERTURN_WORD.search(status) and not matched:
                issues.append({"source": f"{rel}:{n}", "key": key,
                               "reason": "status mentions 推翻 or 作废 without a decision it replaces; check by hand",
                               "text": status[:80]})
            for m in REVISES.finditer(text):
                for r in D_REF.findall(m.group(1)):
                    links.append({"rel": "revises", "dst_key": f"decision:{code}/{_norm_d(r)}"})
            for t in sorted(set(T_REF.findall(text))):
                links.append({"rel": "applies_to", "dst_key": f"work_item:{code}/{t}", "optional": True})
            out.append({"key": key, "kind": "decision", "data": data, "links": links})
    return out


def _intake(root, project, iteration_by_story, issues):
    out = []
    folder = root / "local" / "intake" / "items"
    for f in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            raw = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            issues.append({"source": str(f.relative_to(root)), "reason": "not valid JSON; skipped"})
            continue
        title = raw.get("title") or raw.get("summary")
        if not title:
            issues.append({"source": str(f.relative_to(root)), "reason": "no title; skipped"})
            continue
        item_id = raw.get("id", f.stem)
        wi_key = f"work_item:intake:{item_id}"
        fb_fields = {k: raw[k] for k in PRIVATE_FEEDBACK_FIELDS if raw.get(k) not in (None, [], "", {})}
        skip = {"id", "project", "history", "state", "status", "type", "visibility", *PRIVATE_FEEDBACK_FIELDS}
        data = {k: v for k, v in raw.items() if k not in skip and v not in (None, [], "")}
        raw_status = raw.get("status") or raw.get("state") or "new"
        status = LEGACY_STATE_MAP.get(str(raw_status), "intake")
        raw_type = raw.get("type")
        wi_type = raw_type if raw_type in VALID_WORK_ITEM_TYPES else "feature"
        data.update(title=title, type=wi_type, status=status, visibility="private",
                    project=project, legacy=[item_id],
                    source=str(f.relative_to(root)), intake_history=raw.get("history", []))
        links = [{"rel": "source", "dst": u} for u in raw.get("links", []) if isinstance(u, str)]
        req = raw.get("requirement")
        if req and str(req) in iteration_by_story:
            data["parent_key"] = iteration_by_story[str(req)]
        out.append({"key": wi_key, "kind": "work_item", "data": data, "links": links})
        if fb_fields:
            fb_data = {"title": title, "project": project, "source": str(f.relative_to(root)), **fb_fields}
            out.append({"key": f"feedback:intake:{item_id}", "kind": "feedback",
                        "data": fb_data, "links": [{"rel": "sources", "dst_key": wi_key}]})
    return out


def _requirements(root, project, iteration_by_story, issues):
    out = []
    folder = root / "local" / "requirements"
    for d in sorted(p for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []:
        if d.name in iteration_by_story:
            # The work_item already exists: only note where its working files are.
            out.append({"key": iteration_by_story[d.name], "kind": "work_item", "merge_only": True,
                        "data": {"workdir": str(d.relative_to(root))}, "links": []})
            continue
        head = next((d / n for n in ("record.md", "plan.md", "index.md") if (d / n).is_file()), None)
        if head is None:
            mds = sorted(d.glob("*.md"))
            head = mds[0] if mds else None
        if head is None:
            issues.append({"source": str(d.relative_to(root)), "reason": "no Markdown file to name it; skipped"})
            continue
        data = {"title": _title(head), "type": "feature", "visibility": "shared", "project": project,
                "status": "ready", "status_note": "not known at import", "legacy": [d.name],
                "workdir": str(d.relative_to(root)), "source": str(head.relative_to(root))}
        if d.name.isdigit():
            data["tapd_story"] = d.name
        out.append({"key": f"work_item:req:{d.name}", "kind": "work_item", "data": data, "links": []})
        issues.append({"source": str(d.relative_to(root)), "key": f"work_item:req:{d.name}",
                       "reason": "requirement folder imported as a work_item with unknown status"})
    return out
