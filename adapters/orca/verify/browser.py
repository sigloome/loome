"""Browser verification executor adapter for Orca (standard library only).

Wraps verified Orca embedded browser CLI commands (`orca tab create|list|close`, `orca goto`,
`orca snapshot`, `orca eval`) per `D-4904b03c` so loome delegates browser verification without
building or duplicating a browser engine in `core/`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Sequence

DEFAULT_TIMEOUT = 30
SELECTOR_PREFIXES = ("identity:", "id:", "folder:", "name:", "branch:", "issue:", "path:")
SPECIAL_SELECTORS = ("active", "current", "all")


def resolve_orca_bin(orca_bin: str | Path | None = None) -> str | None:
    """Resolve the Orca CLI binary path from explicit override, $ORCA_BIN, or PATH."""
    if orca_bin is not None:
        raw = str(orca_bin).strip()
        if not raw:
            return None
        path = Path(raw)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        return shutil.which(raw)
    env_bin = os.environ.get("ORCA_BIN", "").strip()
    if env_bin:
        path = Path(env_bin)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        return shutil.which(env_bin)
    return shutil.which("orca")


def is_available(orca_bin: str | Path | None = None) -> bool:
    """True when an executable Orca CLI binary is reachable."""
    return resolve_orca_bin(orca_bin) is not None


def _selector(worktree: str | Path | None) -> str | None:
    if worktree is None:
        return None
    raw = str(worktree).strip()
    if not raw:
        return None
    if raw in SPECIAL_SELECTORS or raw.startswith(SELECTOR_PREFIXES):
        return raw
    return f"path:{raw}"


def _parse_json_stdout(stdout: str) -> Any:
    text = stdout.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _run_orca(cmd: list[str], *, timeout: int = DEFAULT_TIMEOUT) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return {"ok": False, "error": "orca_not_found", "command": cmd, "data": None}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timeout after {timeout}s", "command": cmd, "data": None}
    except OSError as exc:
        return {"ok": False, "error": str(exc), "command": cmd, "data": None}

    parsed = _parse_json_stdout(proc.stdout)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit status {proc.returncode}").strip()
        return {
            "ok": False,
            "error": detail,
            "returncode": proc.returncode,
            "command": cmd,
            "data": parsed,
        }
    return {
        "ok": True,
        "returncode": 0,
        "command": cmd,
        "data": parsed,
        "stdout": proc.stdout,
    }


def _extract_page_id(parsed: Any) -> str | None:
    if isinstance(parsed, dict):
        for key in ("page", "pageId", "id"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        nested = parsed.get("tab") or parsed.get("result")
        if isinstance(nested, dict):
            return _extract_page_id(nested)
    return None


def _extract_eval_value(parsed: Any, stdout: str) -> Any:
    if isinstance(parsed, dict):
        for key in ("value", "result"):
            if key in parsed:
                return parsed[key]
        return parsed
    if parsed is not None:
        return parsed
    return stdout.strip()


def list_tabs(
    *,
    worktree: str | Path | None = None,
    orca_bin: str | Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """List open browser tabs via `orca tab list --json`."""
    resolved = resolve_orca_bin(orca_bin)
    if not resolved:
        return {"ok": False, "error": "orca_not_found", "tabs": [], "command": [], "data": None}

    cmd = [resolved, "tab", "list"]
    sel = _selector(worktree)
    if sel:
        cmd.extend(["--worktree", sel])
    cmd.append("--json")

    res = _run_orca(cmd, timeout=timeout)
    data = res.get("data")
    tabs: list[dict[str, Any]] = []
    if res["ok"]:
        if isinstance(data, list):
            tabs = [t for t in data if isinstance(t, dict)]
        elif isinstance(data, dict):
            for key in ("tabs", "pages", "items"):
                if isinstance(data.get(key), list):
                    tabs = [t for t in data[key] if isinstance(t, dict)]
                    break
    res["tabs"] = tabs
    return res


def open_url(
    url: str,
    *,
    worktree: str | Path | None = None,
    page: str | None = None,
    create_tab: bool = False,
    profile: str | None = None,
    headless: bool = False,
    expect_url: str | None = None,
    focus: bool = False,
    orca_bin: str | Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Open or navigate to `url` in Orca's embedded browser (`orca tab create` or `orca goto`)."""
    target = str(url).strip()
    if not target:
        raise ValueError("url must be a non-empty string")
    resolved = resolve_orca_bin(orca_bin)
    if not resolved:
        return {"ok": False, "error": "orca_not_found", "url": target, "page": page, "command": [], "data": None}

    sel = _selector(worktree)
    use_create = create_tab or bool(profile) or headless
    if use_create:
        cmd = [resolved, "tab", "create", "--url", target]
        if sel:
            cmd.extend(["--worktree", sel])
        if profile:
            cmd.extend(["--profile", profile])
        if headless:
            cmd.append("--headless")
        if focus:
            cmd.append("--focus")
        cmd.append("--json")
    else:
        cmd = [resolved, "goto", "--url", target]
        if sel:
            cmd.extend(["--worktree", sel])
        if page:
            cmd.extend(["--page", page])
        if expect_url:
            cmd.extend(["--expect-url", expect_url])
        cmd.append("--json")

    res = _run_orca(cmd, timeout=timeout)
    res["url"] = target
    res["page"] = _extract_page_id(res.get("data")) or page
    return res


def close_tab(
    *,
    page: str | None = None,
    index: int | None = None,
    worktree: str | Path | None = None,
    orca_bin: str | Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Close a browser tab via `orca tab close --json`."""
    resolved = resolve_orca_bin(orca_bin)
    if not resolved:
        return {"ok": False, "error": "orca_not_found", "command": [], "data": None}

    cmd = [resolved, "tab", "close"]
    if page:
        cmd.extend(["--page", page])
    if index is not None:
        cmd.extend(["--index", str(index)])
    sel = _selector(worktree)
    if sel:
        cmd.extend(["--worktree", sel])
    cmd.append("--json")
    return _run_orca(cmd, timeout=timeout)


def capture_snapshot(
    *,
    worktree: str | Path | None = None,
    page: str | None = None,
    interactive: bool = False,
    compact: bool = False,
    depth: int | None = None,
    selector: str | None = None,
    urls: bool = False,
    delta: bool = False,
    full: bool = False,
    orca_bin: str | Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Capture an accessibility snapshot via `orca snapshot --json`."""
    if delta and full:
        raise ValueError("delta and full cannot both be True")
    resolved = resolve_orca_bin(orca_bin)
    if not resolved:
        return {"ok": False, "error": "orca_not_found", "snapshot": None, "command": [], "data": None}

    cmd = [resolved, "snapshot"]
    if interactive:
        cmd.append("--interactive")
    if compact:
        cmd.append("--compact")
    if depth is not None:
        if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0:
            raise ValueError("depth must be a non-negative integer")
        cmd.extend(["--depth", str(depth)])
    if selector:
        cmd.extend(["--selector", selector])
    if urls:
        cmd.append("--urls")
    if delta:
        cmd.append("--delta")
    elif full:
        cmd.append("--full")
    sel = _selector(worktree)
    if sel:
        cmd.extend(["--worktree", sel])
    if page:
        cmd.extend(["--page", page])
    cmd.append("--json")

    res = _run_orca(cmd, timeout=timeout)
    data = res.get("data")
    if res["ok"]:
        if isinstance(data, dict) and "snapshot" in data:
            res["snapshot"] = data["snapshot"]
        elif data is not None:
            res["snapshot"] = data
        else:
            res["snapshot"] = (res.get("stdout") or "").strip()
    else:
        res["snapshot"] = None
    return res


def evaluate(
    expression: str,
    *,
    worktree: str | Path | None = None,
    page: str | None = None,
    expect_url: str | None = None,
    orca_bin: str | Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Evaluate JavaScript in the page context via `orca eval --expression <js> --json`."""
    expr = str(expression).strip()
    if not expr:
        raise ValueError("expression must be a non-empty string")
    resolved = resolve_orca_bin(orca_bin)
    if not resolved:
        return {"ok": False, "error": "orca_not_found", "value": None, "command": [], "data": None}

    cmd = [resolved, "eval", "--expression", expr]
    sel = _selector(worktree)
    if sel:
        cmd.extend(["--worktree", sel])
    if page:
        cmd.extend(["--page", page])
    if expect_url:
        cmd.extend(["--expect-url", expect_url])
    cmd.append("--json")

    res = _run_orca(cmd, timeout=timeout)
    res["value"] = _extract_eval_value(res.get("data"), res.get("stdout", "")) if res["ok"] else None
    return res


def verify_page(
    url: str,
    *,
    checks: Sequence[str | dict[str, Any]] = (),
    snapshot: bool = True,
    interactive: bool = False,
    compact: bool = False,
    worktree: str | Path | None = None,
    page: str | None = None,
    create_tab: bool = False,
    headless: bool = False,
    profile: str | None = None,
    orca_bin: str | Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Open `url`, optionally capture a snapshot, and run JS assertions via Orca CLI."""
    opened = open_url(
        url,
        worktree=worktree,
        page=page,
        create_tab=create_tab,
        headless=headless,
        profile=profile,
        orca_bin=orca_bin,
        timeout=timeout,
    )
    if not opened["ok"]:
        return {
            "ok": False,
            "url": url,
            "page": opened.get("page"),
            "open": opened,
            "snapshot": None,
            "checks": [],
            "passed": 0,
            "failed": 0,
            "error": opened.get("error"),
        }

    active_page = opened.get("page") or page
    snap_res = None
    if snapshot:
        snap_res = capture_snapshot(
            worktree=worktree,
            page=active_page,
            interactive=interactive,
            compact=compact,
            orca_bin=orca_bin,
            timeout=timeout,
        )

    check_results: list[dict[str, Any]] = []
    passed = 0
    failed = 0
    for idx, spec in enumerate(checks):
        if isinstance(spec, str):
            name, expr, has_expected, expected = f"check_{idx + 1}", spec.strip(), False, None
        elif isinstance(spec, dict):
            raw_expr = spec.get("expression")
            expr = raw_expr.strip() if isinstance(raw_expr, str) else ""
            name = str(spec.get("name") or f"check_{idx + 1}")
            has_expected = "expected" in spec
            expected = spec.get("expected")
        else:
            raise ValueError(f"check {idx} must be a JS expression string or dict")

        if not expr:
            failed += 1
            check_results.append({
                "name": name,
                "expression": expr,
                "ok": False,
                "value": None,
                **({"expected": expected} if has_expected else {}),
                "error": "expression must be a non-empty string",
            })
            continue

        ev = evaluate(
            expr,
            worktree=worktree,
            page=active_page,
            orca_bin=orca_bin,
            timeout=timeout,
        )
        if not ev["ok"]:
            ok = False
            err = ev.get("error")
        elif has_expected:
            actual = ev["value"]
            if isinstance(actual, bool) or isinstance(expected, bool):
                ok = (type(actual) is type(expected)) and (actual == expected)
            else:
                ok = actual == expected
            err = None if ok else f"expected {expected!r}, got {actual!r}"
        else:
            ok = bool(ev["value"])
            err = None if ok else f"expression evaluated falsy: {ev['value']!r}"

        if ok:
            passed += 1
        else:
            failed += 1
        check_results.append({
            "name": name,
            "expression": expr,
            "ok": ok,
            "value": ev.get("value"),
            **({"expected": expected} if has_expected else {}),
            **({"error": err} if err else {}),
        })

    snap_ok = True if snap_res is None else bool(snap_res["ok"])
    overall_ok = snap_ok and failed == 0
    return {
        "ok": overall_ok,
        "url": url,
        "page": active_page,
        "open": opened,
        "snapshot": snap_res,
        "checks": check_results,
        "passed": passed,
        "failed": failed,
    }
