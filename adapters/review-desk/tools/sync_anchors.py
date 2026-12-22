#!/usr/bin/env python3
"""Scan `pid('...')` calls from configured surface repositories and generate anchor tables.

Project-neutral anchor scanner: surface repositories, page classification rules,
routes, drawer hints, and expected surface spec parity rules are supplied via a
JSON config file (`--config`) rather than hardcoded in the plugin. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCAL_SPECS = ROOT / "local" / "specs.json"
DEFAULT_SPECS = ROOT / "data" / "specs.json"
DEFAULT_OUT_DIR = ROOT / "local" / "anchors"
DEFAULT_ATTRIBUTION_OUT = ROOT / "local" / "attribution.json"

PID_CALL_RE = re.compile(r"""\bpid\(\s*(['"])([a-z][a-z0-9]*(?:\.[a-z0-9][a-z0-9-]*){2,})\1""")
ROW_KEYED_PID_RE = re.compile(r"""\bpid\(\s*(['"])([a-z][a-z0-9]*(?:\.[a-z0-9][a-z0-9-]*){2,})\1\s*,""")
PREFIX_RE = re.compile(r"^([a-z]+)(\d+[a-z]?)$")
SPEC_ID_RE = re.compile(r"\b([A-Z]{2,3}-\d{2}[A-Z]?)\b")
SOURCE_EXTS = frozenset({".tsx", ".ts", ".jsx", ".js", ".vue"})
SKIP_DIRS = frozenset({"node_modules", "dist", "dist-h5", ".git", "__test__", "__tests__", "coverage"})

DRAWER_AREA_HINTS = (
    "-form", "-detail", "modal", "drawer", "ledger", "homework",
    "order-detail", "custom-course",
)


def load_sync_config(path: Path | None) -> dict:
    """Load optional JSON surface-sync configuration."""
    if path is None:
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"sync config must be a JSON object: {path}")
    return data


def check_surface_parity(
    surface_specs: dict[str, set[str]],
    valid_specs: set[str],
    expected_surface_specs: dict[str, set[str] | frozenset[str] | list[str]] | None = None,
) -> dict[str, list[str]]:
    """Return missing expected spec IDs per surface (intersected with valid_specs)."""
    missing: dict[str, list[str]] = {}
    for surface, expected in (expected_surface_specs or {}).items():
        required = set(expected) & valid_specs
        gap = sorted(required - surface_specs.get(surface, set()))
        if gap:
            missing[surface] = gap
    return missing


def map_spec_id(
    pid_val: str,
    valid_specs: set[str],
    sub_spec_rules: list[dict] | None = None,
) -> str | None:
    """Derive spec id (e.g. KC-01, KC-05A) from a pid literal and match against valid_specs."""
    parts = pid_val.split(".", 2)
    if len(parts) < 3:
        return None
    prefix, area, _ = parts
    for rule in sub_spec_rules or ():
        if (
            rule.get("prefix") == prefix
            and rule.get("area_contains", "") in area
            and rule.get("spec") in valid_specs
        ):
            return str(rule["spec"])
    m = PREFIX_RE.match(prefix)
    if not m:
        return None
    candidate = f"{m.group(1).upper()}-{m.group(2).upper()}"
    return candidate if candidate in valid_specs else None


def is_test_file(path: Path) -> bool:
    name = path.name.lower()
    return ".test." in name or ".spec." in name


def scan_pids(scan_root: Path) -> list[tuple[str, str]]:
    """Return sorted unique (pid, relative_posix_path) tuples found under scan_root."""
    found: dict[str, str] = {}
    if not scan_root.is_dir():
        return []
    for path in sorted(scan_root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in SOURCE_EXTS:
            continue
        rel_path = path.relative_to(scan_root)
        if any(part in SKIP_DIRS for part in rel_path.parts) or is_test_file(path):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        rel = rel_path.as_posix()
        for match in PID_CALL_RE.finditer(text):
            pid_val = match.group(2)
            if pid_val not in found:
                found[pid_val] = rel
    return sorted(found.items())


def scan_row_keyed_pids(scan_root: Path) -> set[str]:
    """Return pids invoked with a second argument (e.g. `pid('kc05.course.open', row.id)`)."""
    found: set[str] = set()
    if not scan_root.is_dir():
        return found
    for path in sorted(scan_root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in SOURCE_EXTS:
            continue
        rel_path = path.relative_to(scan_root)
        if any(part in SKIP_DIRS for part in rel_path.parts) or is_test_file(path):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for match in ROW_KEYED_PID_RE.finditer(text):
            found.add(match.group(2))
    return found


def classify_page(rel_path: str, page_rules: list[dict], default_page: str) -> str:
    """Match a source file path against ordered `{needles, page}` rules."""
    low = rel_path.lower()
    for rule in page_rules:
        needles = rule.get("needles") or ()
        if any(str(n).lower() in low for n in needles):
            return str(rule["page"])
    return default_page


def needs_action(
    pid_val: str,
    rel_path: str = "",
    *,
    needs_by_pid: dict[str, str] | None = None,
    drawer_path_rules: list[dict] | None = None,
) -> str | None:
    """Return a navigation hint when an anchor lives inside a drawer/modal/subpage."""
    if needs_by_pid and pid_val in needs_by_pid:
        return needs_by_pid[pid_val]
    low = rel_path.lower()
    if low and drawer_path_rules:
        for rule in drawer_path_rules:
            needles = rule.get("needles") or ()
            if any(str(n).lower() in low for n in needles):
                return str(rule["hint"])
        return None
    parts = pid_val.split(".", 2)
    if len(parts) == 3 and any(hint in parts[1] for hint in DRAWER_AREA_HINTS):
        return "需打开对应抽屉/弹窗或详情页后出现"
    return None


def precondition_note(
    pid_val: str,
    rel_path: str,
    is_row_keyed: bool,
    *,
    notes_by_pid: dict[str, str] | None = None,
    row_keyed_note: str | None = None,
) -> str | None:
    """Return an actionable precondition hint when configured or row-keyed."""
    if notes_by_pid and pid_val in notes_by_pid:
        return notes_by_pid[pid_val]
    if is_row_keyed:
        return row_keyed_note or "行内操作：列表至少有 1 条数据时显示"
    return None


def build_surface_anchors(
    surface: str,
    scan_root: Path,
    specs: dict[str, dict],
    surface_cfg: dict | None = None,
) -> tuple[dict, int]:
    """Scan a surface source directory and return ({pages, routes, globalPids, anchors}, skipped_count)."""
    cfg = surface_cfg or {}
    pages_map = dict(cfg.get("pages") or {"default": surface})
    default_page = str(cfg.get("default_page") or next(iter(pages_map)))
    page_rules = list(cfg.get("page_rules") or [])
    routes = dict(cfg.get("routes") or {})
    global_pids = list(cfg.get("globalPids") or [])
    sub_spec_rules = list(cfg.get("sub_spec_rules") or [])
    needs_by_pid = dict(cfg.get("needs_by_pid") or {})
    drawer_path_rules = list(cfg.get("drawer_path_rules") or [])
    notes_by_pid = dict(cfg.get("notes_by_pid") or {})
    row_keyed_note = cfg.get("row_keyed_note")
    track_row_keyed = bool(cfg.get("track_row_keyed", surface == "admin"))

    valid_specs = set(specs)
    row_keyed = scan_row_keyed_pids(scan_root) if track_row_keyed else set()
    anchors: list[dict] = []
    skipped = 0
    for pid_val, rel in scan_pids(scan_root):
        spec_id = map_spec_id(pid_val, valid_specs, sub_spec_rules=sub_spec_rules)
        if spec_id is None:
            skipped += 1
            continue
        _, area, elem = pid_val.split(".", 2)
        spec_name = specs[spec_id].get("name") or spec_id
        nd = needs_action(
            pid_val,
            rel,
            needs_by_pid=needs_by_pid,
            drawer_path_rules=drawer_path_rules,
        )
        note = precondition_note(
            pid_val,
            rel,
            pid_val in row_keyed,
            notes_by_pid=notes_by_pid,
            row_keyed_note=row_keyed_note,
        )
        entry: dict = {
            "id": pid_val,
            "page": classify_page(rel, page_rules, default_page),
            "state": "drawer" if nd else "page",
            "spec": spec_id,
            "title": f"{spec_name} · {area}.{elem}",
        }
        if nd:
            entry["needs"] = nd
        if note:
            entry["note"] = note
        anchors.append(entry)
    return {
        "pages": pages_map,
        "routes": routes,
        "globalPids": global_pids,
        "anchors": anchors,
    }, skipped


def resolve_repo_root(explicit: str | None, repos_root: Path | None, repo_name: str) -> Path | None:
    """Resolve the repository root directory from an explicit path or repos_root."""
    if explicit:
        base = Path(explicit).expanduser().resolve()
        return base if base.is_dir() else None
    if repos_root is None or not repo_name:
        return None
    direct = repos_root / repo_name
    if direct.is_dir():
        return direct
    for cand in sorted(repos_root.glob(f"{repo_name}-*")):
        if cand.is_dir():
            return cand
    return None


def resolve_repo_path(explicit: str | None, repos_root: Path | None, repo_name: str, sub_path: str) -> Path | None:
    """Resolve the scan directory for a surface from an explicit repo path or repos_root."""
    repo_root = resolve_repo_root(explicit, repos_root, repo_name)
    if repo_root is None:
        return None
    if not sub_path:
        return repo_root
    sub = repo_root / sub_path
    return sub if sub.is_dir() else repo_root


def _cell_list(value: str) -> list[str]:
    clean = value.strip()
    if not clean or clean in ("无", "-", "—", "N/A", "none"):
        return []
    return [clean]


def parse_attribution_md(path: Path, repo_name: str, surface: str) -> list[dict]:
    """Parse 4-column markdown tables from `.proto/<iter>/attribution.md` into attribution entries."""
    items: list[dict] = []
    for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not (line.startswith("|") and line.endswith("|")):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 4:
            continue
        if cells[0] in ("区块 / 功能点", "功能点") or all(set(c) <= {"-", ":"} for c in cells if c):
            continue
        area, requested, added, reason = cells[0], cells[1], cells[2], cells[3]
        spec_match = SPEC_ID_RE.search(area) or SPEC_ID_RE.search(requested)
        items.append({
            "spec": spec_match.group(1) if spec_match else "",
            "repo": repo_name,
            "surface": surface,
            "area": area,
            "requested": _cell_list(requested),
            "self_added": _cell_list(added),
            "reasons": _cell_list(reason),
        })
    return items


def sync_attributions(repo_roots: list[tuple[str, str, Path]], out_file: Path) -> int:
    """Collect `.proto/*/attribution.md` tables across repos into attribution.json."""
    items: list[dict] = []
    requirements: list[str] = []
    for surface, repo_name, repo_root in repo_roots:
        proto_dir = repo_root / ".proto"
        if not proto_dir.is_dir():
            continue
        for attr_md in sorted(proto_dir.glob("*/attribution.md")):
            req = attr_md.parent.name
            if req not in requirements:
                requirements.append(req)
            items.extend(parse_attribution_md(attr_md, repo_name, surface))
    if not items:
        return 0
    out_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "requirement": requirements[0] if requirements else "",
        "items": items,
    }
    out_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return len(items)


def _parse_surface_overrides(items: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in items:
        if "=" not in raw:
            raise ValueError(f"--surface-repo expects <surface>=<path>, got {raw!r}")
        sid, path = raw.split("=", 1)
        out[sid.strip()] = path.strip()
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate anchor tables by scanning pid() calls in configured repos.")
    ap.add_argument("--specs", help="specs.json path (default: local/specs.json if present, else data/specs.json)")
    ap.add_argument("--config", help="JSON file describing surfaces, repos, page rules, routes, and expected specs")
    ap.add_argument("--repos-root", help="directory containing surface repositories")
    ap.add_argument("--surface-repo", action="append", default=[], help="explicit <surface>=<repo_path> override")
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="output directory (default: local/anchors)")
    ap.add_argument("--attribution-out", default=str(DEFAULT_ATTRIBUTION_OUT),
                    help="output path for synced attribution.json (default: local/attribution.json)")
    ap.add_argument("--strict", action="store_true", help="fail if any surface repo is missing or any spec is uncovered")
    ap.add_argument("--check-surface-parity", action="store_true",
                    help="fail if any surface misses expected spec IDs from config")
    args = ap.parse_args(argv)

    specs_file = Path(args.specs).expanduser().resolve() if args.specs else (
        LOCAL_SPECS if LOCAL_SPECS.is_file() else DEFAULT_SPECS
    )
    if not specs_file.is_file():
        print(f"sync_anchors: specs file not found: {specs_file}", file=sys.stderr)
        return 1
    specs_data = json.loads(specs_file.read_text(encoding="utf-8"))
    specs = specs_data.get("specs")
    if not isinstance(specs, dict) or not specs:
        print(f"sync_anchors: invalid specs map in {specs_file}", file=sys.stderr)
        return 1

    try:
        cfg = load_sync_config(Path(args.config).expanduser().resolve() if args.config else None)
        overrides = _parse_surface_overrides(args.surface_repo)
    except (OSError, ValueError) as exc:
        print(f"sync_anchors: {exc}", file=sys.stderr)
        return 1

    surfaces_cfg: dict[str, dict] = dict(cfg.get("surfaces") or {})
    for sid in overrides:
        surfaces_cfg.setdefault(sid, {"repo": sid})
    if not surfaces_cfg:
        print("sync_anchors: no surfaces configured (pass --config or --surface-repo)", file=sys.stderr)
        return 1

    repos_root = Path(args.repos_root).expanduser().resolve() if args.repos_root else ROOT.parent
    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    covered_specs: set[str] = set()
    surface_specs_map: dict[str, set[str]] = {}
    missing_surfaces: list[str] = []
    resolved_roots: list[tuple[str, str, Path]] = []

    for surface, scfg in surfaces_cfg.items():
        repo_name = str(scfg.get("repo") or surface)
        sub_path = str(scfg.get("sub_path") or "")
        explicit = overrides.get(surface)
        repo_root = resolve_repo_root(explicit, repos_root, repo_name)
        if repo_root is not None:
            resolved_roots.append((surface, repo_name, repo_root))
        scan_root = resolve_repo_path(explicit, repos_root, repo_name, sub_path)
        if scan_root is None:
            missing_surfaces.append(f"{surface} ({repo_name})")
            continue
        payload, skipped = build_surface_anchors(surface, scan_root, specs, scfg)
        (out_dir / f"{surface}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        surface_specs = {a["spec"] for a in payload["anchors"]}
        surface_specs_map[surface] = surface_specs
        covered_specs.update(surface_specs)
        print(
            f"sync_anchors: {surface}: {len(payload['anchors'])} anchors covering "
            f"{len(surface_specs)} specs (skipped={skipped}) <- {scan_root}"
        )

    attr_out = Path(args.attribution_out).expanduser().resolve()
    attr_count = sync_attributions(resolved_roots, attr_out)
    if attr_count:
        print(f"sync_anchors: attribution: {attr_count} rows -> {attr_out}")

    uncovered = sorted(set(specs) - covered_specs)
    print(f"sync_anchors: total spec coverage {len(covered_specs)}/{len(specs)} (missing={len(uncovered)})")
    if uncovered:
        print(f"sync_anchors: uncovered specs: {', '.join(uncovered)}", file=sys.stderr)
    if missing_surfaces:
        print(f"sync_anchors: repos not found: {', '.join(missing_surfaces)}", file=sys.stderr)
    expected_parity = {
        sid: scfg.get("expected_specs") or []
        for sid, scfg in surfaces_cfg.items()
        if scfg.get("expected_specs")
    }
    parity_gaps = check_surface_parity(surface_specs_map, set(specs), expected_parity) if args.check_surface_parity else {}
    if parity_gaps:
        for surface, gap in sorted(parity_gaps.items()):
            print(f"sync_anchors: {surface} missing expected specs: {', '.join(gap)}", file=sys.stderr)
    if (args.strict and (missing_surfaces or uncovered)) or (args.check_surface_parity and (missing_surfaces or parity_gaps)):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
