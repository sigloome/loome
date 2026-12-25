"""Post-merge / post-release decision promotion (RFC §8.4, Track A).

Finds active `decided` decisions at `stage in ("prototype", "dev")` linked to a
work item that have not yet been promoted, previews proposed `online` clones
(remapping branch refs in `repos`/`scopes` to the target online branch and
checking git merge ancestry when local checkouts are available), and on
`--confirm` creates the `online` records, adds `<online> promotes <source>`
(and optional `ships_in <release>`) links, and runs `checks.sync()`.

Tool-agnostic; Python standard library only.
"""

from __future__ import annotations

import copy
import hashlib
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
STORE_DIR = HERE.parent / "store"
if str(STORE_DIR) not in sys.path:
    sys.path.append(str(STORE_DIR))

import checks as checks_mod
from data import label, numbers
import decision_check
import model as store_model

PROMOTABLE_STAGES = ("prototype", "dev")
DEFAULT_TARGET_BRANCH = "main"
PRESERVED_FIELDS = (
    "decided_by",
    "decision_origin",
    "decided_at",
    "date",
    "type",
    "scope",
    "project",
    "projects",
    "question",
    "recommendation",
    "decision",
    "chosen",
    "candidates",
    "user_words",
    "topics",
    "source",
    "context",
    "consequences",
    "delta_op",
)


class DecisionPromoteError(ValueError):
    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


def validate_target_branch(branch: str) -> str:
    """Validate that `branch` is a well-formed online branch or release tag."""
    if not isinstance(branch, str):
        raise DecisionPromoteError("--target-branch must be a string", "usage")
    clean = branch.strip()
    if (
        not clean
        or clean != branch
        or any(c.isspace() for c in clean)
        or clean.startswith("/")
        or clean.endswith("/")
        or "//" in clean
    ):
        raise DecisionPromoteError(f"invalid --target-branch {branch!r}", "usage")
    stage = store_model.branch_stage(clean)
    if stage != "online":
        raise DecisionPromoteError(
            f"--target-branch {clean!r} maps to stage {stage!r}, not 'online' "
            "(use main, master, prod, production, release/*, or vX.Y[.Z])",
            "usage",
        )
    return clean


def remap_repos(repos: list[str] | None, target_branch: str) -> list[str]:
    """Map every `<repo>` or `<repo>:<branch>` entry to `<repo>:<target_branch>`."""
    out: list[str] = []
    seen: set[str] = set()
    for entry in repos or ():
        if not isinstance(entry, str) or not entry:
            continue
        repo, _ = store_model.parse_repo_ref(entry)
        if not repo:
            continue
        mapped = f"{repo}:{target_branch}"
        if mapped not in seen:
            seen.add(mapped)
            out.append(mapped)
    return out


def remap_scopes(scopes: list[str] | None, target_branch: str) -> list[str]:
    """Map branch qualifiers in `scopes` to `target_branch` while keeping plain path globs intact."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in scopes or ():
        if not isinstance(raw, str) or not raw:
            continue
        lhs, sep, rhs = raw.partition(":")
        if not sep:
            mapped = raw
        elif "@" in lhs:
            repo, _branch, _glob = store_model.parse_scope(raw)
            mapped = f"{repo}@{target_branch}:{rhs}"
        elif decision_check._is_branch_only_scope(lhs, rhs):
            mapped = f"{lhs}:{target_branch}"
        else:
            mapped = raw
        if mapped not in seen:
            seen.add(mapped)
            out.append(mapped)
    return out


def _normalize_promoted_decided_by(src_data: dict) -> tuple[str, str | None]:
    """Return a valid structured `decided_by` for a promoted online clone plus an optional warning."""
    raw = src_data.get("decided_by")
    if store_model.is_valid_decided_by(raw):
        return raw, None
    fallback = store_model.LEGACY_UNATTRIBUTED
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return fallback, (
            f"missing decided_by on source; cloned online decision attributed to {fallback!r} (source untouched)"
        )
    return fallback, (
        f"legacy non-conforming decided_by {raw!r} on source; "
        f"cloned online decision attributed to {fallback!r} (source untouched)"
    )


def build_online_proposal(
    src_data: dict,
    target_branch: str,
    *,
    warnings_out: list[str] | None = None,
) -> dict:
    """Build and validate the proposed `online` decision data cloned from `src_data`."""
    proposed: dict = {
        "title": src_data["title"],
        "status": "decided",
        "stage": "online",
    }
    for key in PRESERVED_FIELDS:
        if key == "decided_by":
            continue
        if key in src_data and src_data[key] is not None:
            proposed[key] = copy.deepcopy(src_data[key])
    actor, actor_warning = _normalize_promoted_decided_by(src_data)
    proposed["decided_by"] = actor
    if actor_warning and warnings_out is not None:
        warnings_out.append(actor_warning)
    if src_data.get("repos"):
        proposed["repos"] = remap_repos(src_data["repos"], target_branch)
    if src_data.get("scopes"):
        proposed["scopes"] = remap_scopes(src_data["scopes"], target_branch)
    try:
        return store_model.validate("decision", proposed, require_decided_by=True)
    except store_model.ModelError as exc:
        raise DecisionPromoteError(f"cannot build online decision for {src_data.get('title')!r}: {exc}", exc.code) from exc


def _resolve_repo_path(conf, repo_name: str, repo_roots: dict[str, Path] | None = None) -> Path | None:
    if repo_roots and repo_name in repo_roots:
        p = Path(repo_roots[repo_name]).expanduser().resolve()
        if p.is_dir():
            return p
    repos_cfg = conf.delivery.get("repositories") if conf is not None else None
    if isinstance(repos_cfg, dict):
        entry = repos_cfg.get(repo_name)
        if isinstance(entry, dict) and isinstance(entry.get("path"), str):
            raw = Path(entry["path"]).expanduser()
            p = raw if raw.is_absolute() else (conf.root / raw)
            if p.is_dir():
                return p.resolve()
    if conf is not None and conf.root and conf.root.is_dir():
        if conf.root.name == repo_name and (conf.root / ".git").exists():
            return conf.root.resolve()
    return None


def _git_ref_exists(repo_path: Path, ref: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )
    return proc.returncode == 0


def check_branch_ancestry(
    conf,
    src_data: dict,
    target_branch: str,
    repo_roots: dict[str, Path] | None = None,
) -> list[dict]:
    """Check `git merge-base --is-ancestor` for every branch referenced by `src_data`."""
    checks: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for repo_name, src_branch in store_model.extract_branches(src_data):
        if (repo_name, src_branch) in seen:
            continue
        seen.add((repo_name, src_branch))
        repo_path = _resolve_repo_path(conf, repo_name, repo_roots=repo_roots)
        if repo_path is None:
            checks.append({
                "repo": repo_name,
                "branch": src_branch,
                "target_branch": target_branch,
                "merged": None,
                "status": "repo_not_found",
            })
            continue
        if not _git_ref_exists(repo_path, src_branch) or not _git_ref_exists(repo_path, target_branch):
            checks.append({
                "repo": repo_name,
                "branch": src_branch,
                "target_branch": target_branch,
                "merged": None,
                "status": "ref_not_found",
            })
            continue
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "merge-base", "--is-ancestor", src_branch, target_branch],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
        )
        if proc.returncode == 0:
            checks.append({
                "repo": repo_name,
                "branch": src_branch,
                "target_branch": target_branch,
                "merged": True,
                "status": "ancestor",
            })
        elif proc.returncode == 1:
            checks.append({
                "repo": repo_name,
                "branch": src_branch,
                "target_branch": target_branch,
                "merged": False,
                "status": "not_ancestor",
            })
        else:
            checks.append({
                "repo": repo_name,
                "branch": src_branch,
                "target_branch": target_branch,
                "merged": None,
                "status": "git_error",
            })
    return checks


def _record_summary(rec: dict) -> dict:
    data = rec.get("data", {})
    out = {
        **numbers(rec),
        "id": rec["id"],
        "alias": rec["alias"],
        "title": data.get("title"),
        "status": data.get("status"),
    }
    for key in ("stage", "type", "scope", "decided_by", "decision_origin", "repos", "scopes"):
        if data.get(key):
            out[key] = data[key]
    return out


def _promote_op_id(source_id: str, target_branch: str) -> str:
    seed = f"{source_id}|{target_branch}".encode("utf-8")
    return "promote-" + hashlib.sha256(seed).hexdigest()[:16]


def promote(
    conf,
    db,
    work_item: str,
    *,
    release: str | None = None,
    target_branch: str = DEFAULT_TARGET_BRANCH,
    confirm: bool = False,
    repo_roots: dict[str, Path] | None = None,
) -> tuple[dict, list[str]]:
    """Preview (default) or execute (`confirm=True`) promotion of work item decisions to `online`."""
    target = validate_target_branch(target_branch)

    it = db.get(work_item)
    if it["kind"] != "work_item":
        raise DecisionPromoteError(f"{work_item} is a {it['kind']}, not a work_item", "usage")

    rel_rec = None
    if release:
        rel_rec = db.get(release)
        if rel_rec["kind"] != "release":
            raise DecisionPromoteError(f"{release} is a {rel_rec['kind']}, not a release", "usage")

    linked = db.run("q", "--kind", "decision", "--linked", it["id"])
    full_by_id: dict[str, dict] = {}
    if linked:
        for full in db.get_many([r["id"] for r in linked]):
            if "id" in full:
                full_by_id[full["id"]] = full

    warnings: list[str] = []
    candidates: list[dict] = []
    skipped: list[dict] = []

    for rec in linked:
        data = rec["data"]
        status = data.get("status")
        stage = data.get("stage")
        if status != "decided":
            skipped.append({"source": _record_summary(rec), "reason": f"status is {status}"})
            continue
        if stage not in PROMOTABLE_STAGES:
            skipped.append({"source": _record_summary(rec), "reason": f"stage is {stage or 'unstaged'}"})
            continue

        full = full_by_id.get(rec["id"]) or db.get(rec["id"])
        links_in = (full.get("links") or {}).get("in") or []
        links_out = (full.get("links") or {}).get("out") or []
        promoters = [e["src"] for e in links_in if e.get("rel") == "promotes"]
        if promoters or rec.get("promoted_by"):
            skipped.append({
                "source": _record_summary(rec),
                "reason": "already_promoted",
                "promoted_by": rec.get("promoted_by") or [{"id": pid} for pid in promoters],
            })
            continue

        has_conflict = any(
            e.get("rel") == "conflicts_with" for e in (*links_in, *links_out)
        )
        if has_conflict:
            warnings.append(
                f"{label(rec)} has an open conflicts_with link; review before relying on promoted online rule"
            )

        prop_warnings: list[str] = []
        proposed = build_online_proposal(data, target, warnings_out=prop_warnings)
        for pw in prop_warnings:
            warnings.append(f"{label(rec)}: {pw}")
        ancestry = check_branch_ancestry(conf, data, target, repo_roots=repo_roots)
        for check_item in ancestry:
            if check_item["status"] == "not_ancestor":
                warnings.append(
                    f"{label(rec)}: branch {check_item['repo']}:{check_item['branch']} "
                    f"is not a git ancestor of {target}"
                )

        planned_links = [{"rel": "promotes", "dst": rec["id"], "dst_label": label(rec)}]
        if rel_rec is not None:
            planned_links.append({"rel": "ships_in", "dst": rel_rec["id"], "dst_label": label(rel_rec)})

        candidates.append({
            "source": _record_summary(rec),
            "proposed": proposed,
            "planned_links": planned_links,
            "ancestry": ancestry,
        })

    promoted: list[dict] = []
    checks_sync = None
    if confirm:
        for item in candidates:
            src_id = item["source"]["id"]
            op_id = _promote_op_id(src_id, target)
            add_res = db.add("decision", item["proposed"], op_id=op_id)
            online_rec = add_res["record"]
            created_links = [db.link(online_rec["id"], "promotes", src_id)]
            if rel_rec is not None:
                created_links.append(db.link(online_rec["id"], "ships_in", rel_rec["id"]))
            promoted.append({
                "source": item["source"],
                "online": _record_summary(online_rec),
                "replayed": bool(add_res.get("replayed")),
                "links": created_links,
                "ancestry": item["ancestry"],
            })
        checks_sync = checks_mod.sync(conf, db)

    result = {
        "dry_run": not confirm,
        "confirm": confirm,
        "work_item": {**numbers(it), "id": it["id"], "alias": it["alias"], "title": it["data"].get("title")},
        "release": (
            {**numbers(rel_rec), "id": rel_rec["id"], "alias": rel_rec["alias"], "title": rel_rec["data"].get("title")}
            if rel_rec is not None else None
        ),
        "target_branch": target,
        "candidates": candidates,
        "skipped": skipped,
        "promoted": promoted,
        "checks_sync": checks_sync,
    }
    return result, warnings
