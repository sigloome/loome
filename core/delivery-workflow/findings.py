"""Structured review findings JSONL beside review Markdown (design §5.3).

One JSON line per confirmed finding:
  {"id": "CR-1" | "CK-1a2b3c4d", "location": "file.py:42", "level": "must-fix",
   "fixed_here": true, "reusable": false, ...}

`reusable` findings feed the checks stage as candidate checks; all findings feed
check hit/acted/ignored counts (§4.3) and review_finding signals (§5.1).
Python standard library only; names no host tool.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

LEVELS = ("must-fix", "suggestion", "pending-verification")
REQUIRED_KEYS = ("id", "location", "level", "fixed_here", "reusable")
OPTIONAL_KEYS = ("summary", "repo", "at", "waived_by", "reason")
ALLOWED_KEYS = set(REQUIRED_KEYS) | set(OPTIONAL_KEYS)
ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{1,63}$")
MAX_SUMMARY = 200


class FindingError(ValueError):
    pass


def companion_path(markdown_path: Path) -> Path:
    """Default structured findings path beside a review Markdown file."""
    p = Path(markdown_path)
    return p.with_name(f"{p.stem}.findings.jsonl")


def validate_finding(entry: dict) -> dict:
    """Validate and normalize one structured review finding."""
    if not isinstance(entry, dict):
        raise FindingError("finding must be a JSON object")
    extra = sorted(str(k) for k in set(entry) - ALLOWED_KEYS)
    if extra:
        raise FindingError(f"unknown finding key(s): {', '.join(extra)}")
    missing = [k for k in REQUIRED_KEYS if k not in entry]
    if missing:
        raise FindingError(f"missing required finding key(s): {', '.join(missing)}")

    fid = entry["id"]
    if not isinstance(fid, str) or not ID_RE.match(fid.strip()):
        raise FindingError(f"invalid rubric or check id: {fid!r}")

    loc = entry["location"]
    if not isinstance(loc, str) or not loc.strip():
        raise FindingError("location must be a non-empty file:line string")

    level = entry["level"]
    norm_level = level.strip().lower() if isinstance(level, str) else ""
    if norm_level not in LEVELS:
        raise FindingError(f"level must be one of {', '.join(LEVELS)} (got {level!r})")

    for bkey in ("fixed_here", "reusable"):
        if not isinstance(entry[bkey], bool):
            raise FindingError(f"{bkey} must be true or false")

    out: dict = {
        "id": fid.strip(),
        "location": loc.strip(),
        "level": norm_level,
        "fixed_here": entry["fixed_here"],
        "reusable": entry["reusable"],
    }
    for key in OPTIONAL_KEYS:
        if key not in entry or entry[key] is None:
            continue
        val = entry[key]
        if not isinstance(val, str):
            raise FindingError(f"{key} must be a string")
        text = val.strip()
        if not text:
            continue
        if key == "summary" and len(text) > MAX_SUMMARY:
            text = text[:MAX_SUMMARY]
        out[key] = text
    return out


def write_findings(path: Path, entries: list[dict]) -> Path:
    """Validate and atomically write structured findings JSONL."""
    target = Path(path)
    clean = [validate_finding(e) for e in entries]
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in clean)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return target


def read_findings(path: Path) -> list[dict]:
    """Read and validate every finding line from a JSONL file."""
    target = Path(path)
    if target.is_symlink():
        raise FindingError(f"{target}: refusing to read symlink")
    out: list[dict] = []
    try:
        # Iterate line-by-line (not .splitlines()) so unescaped U+2028/U+2029 inside JSON strings survive.
        with target.open("r", encoding="utf-8") as fh:
            for lineno, raw in enumerate(fh, 1):
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError as exc:
                    raise FindingError(f"{target}:{lineno}: invalid JSON ({exc})") from exc
                try:
                    out.append(validate_finding(obj))
                except FindingError as exc:
                    raise FindingError(f"{target}:{lineno}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise FindingError(f"{target}: invalid UTF-8 ({exc})") from exc
    return out


def iter_finding_files(root: Path) -> list[Path]:
    """Find `findings.jsonl` and `*.findings.jsonl` files under `root` without following symlinks."""
    base = Path(root)
    if not base.is_dir() or base.is_symlink():
        return []
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) / d).is_symlink())
        for name in sorted(filenames):
            if name == "findings.jsonl" or name.endswith(".findings.jsonl"):
                p = Path(dirpath) / name
                if p.is_file() and not p.is_symlink():
                    found.append(p)
    return sorted(found)


def collect_findings(root: Path) -> tuple[list[tuple[Path, dict]], list[str]]:
    """Collect all valid findings under `root`, returning ([(path, finding)], errors)."""
    items: list[tuple[Path, dict]] = []
    errors: list[str] = []
    for path in iter_finding_files(root):
        try:
            for entry in read_findings(path):
                items.append((path, entry))
        except (OSError, FindingError) as exc:
            errors.append(str(exc))
    return items, errors
