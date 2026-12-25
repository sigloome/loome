"""Fetch relative GitLab issue upload attachments (`/uploads/...`) into a private temp directory.

Used during Bug reproduction so agents inspecting frontend/mobile issues can view screenshots and
logs directly instead of failing with `blocked`. Enforces strict path hygiene, size/count caps,
no-redirect auth safety, and private directory/file permissions (`0o700` / `0o600`).

Python standard library only.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

DEFAULT_TIMEOUT_S = 30
DEFAULT_MAX_FILES = 10
DEFAULT_MAX_BYTES = 20 * 1024 * 1024  # 20 MiB per attachment

_UPLOAD_PATH_RE = re.compile(r"(/uploads/[A-Za-z0-9_./%-]+)")


def _load_sibling(rel_parts: tuple[str, ...], mod_name: str):
    path = Path(__file__).resolve().parents[1].joinpath(*rel_parts)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_HOOKS = _load_sibling(("intake", "hooks.py"), "loome_gitlab_intake_hooks_att")
_SENDER = _load_sibling(("handoff", "sender.py"), "loome_gitlab_handoff_sender_att")


def extract_upload_paths(text: Any) -> list[str]:
    """Extract unique, traversal-safe relative `/uploads/...` paths from Markdown/HTML text."""
    if not isinstance(text, str) or not text:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for match in _UPLOAD_PATH_RE.finditer(text):
        raw = match.group(1).rstrip(").,;:\"'")
        if "\\" in raw or "?" in raw or "#" in raw or "\0" in raw:
            continue
        decoded = urllib.parse.unquote(raw)
        parts = [p for p in decoded.split("/") if p]
        if not parts or parts[0] != "uploads" or any(p in (".", "..") for p in parts):
            continue
        if len(parts) < 2:
            continue
        if raw not in seen:
            seen.add(raw)
            out.append(raw)
    return out


def _origin_from_api_base(api_base: str) -> str:
    if api_base.endswith("/api/v4"):
        return api_base[: -len("/api/v4")]
    return api_base.rstrip("/")


def _fetch_issue_description(
    project: str,
    iid: int,
    *,
    runner: Callable[..., subprocess.CompletedProcess],
    timeout: int,
) -> str | None:
    env = dict(os.environ)
    env["GLAB_CHECK_UPDATE"] = "false"
    env["GLAB_SEND_TELEMETRY"] = "false"
    env["GLAB_DEBUG_HTTP"] = "false"
    endpoint = f"projects/{urllib.parse.quote(project, safe='')}/issues/{iid}"
    try:
        proc = runner(
            ["glab", "api", endpoint],
            capture_output=True,
            text=True,
            check=False,
            env=env,
            timeout=timeout,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    try:
        payload = json.loads(proc.stdout or "")
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    desc = payload.get("description")
    return desc if isinstance(desc, str) else None


def _safe_filename(upload_path: str, index: int) -> str:
    name = Path(urllib.parse.unquote(upload_path)).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip("._")
    if not cleaned:
        cleaned = f"attachment-{index}"
    return f"{index:02d}-{cleaned[:80]}"


def _private_mkdir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def fetch_attachments(
    item: dict[str, Any],
    dest_dir: Path | str,
    *,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
    base_url: str | None = None,
    env: Mapping[str, str] | None = None,
    secrets_lookup: Callable[[str], str | None] | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    timeout: int = DEFAULT_TIMEOUT_S,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    """Download GitLab `/uploads/...` attachments referenced by `item` into `dest_dir`."""
    if not isinstance(item, dict):
        return {"files": [], "warnings": []}

    parsed = _HOOKS.parse_issue_ref(item.get("ref"), item.get("links"))
    if parsed is None:
        return {"files": [], "warnings": [], "skipped": "no_issue_ref"}

    texts: list[str] = []
    if isinstance(item.get("summary"), str) and item["summary"].strip():
        texts.append(item["summary"])

    run_fn = runner or subprocess.run
    desc = _fetch_issue_description(parsed["project"], parsed["iid"], runner=run_fn, timeout=timeout)
    if desc:
        texts.append(desc)

    upload_paths: list[str] = []
    seen_paths: set[str] = set()
    for text in texts:
        for up in extract_upload_paths(text):
            if up not in seen_paths:
                seen_paths.add(up)
                upload_paths.append(up)

    if not upload_paths:
        return {"files": [], "warnings": []}

    rest_cfg = _SENDER.resolve_rest_config(
        base_url=base_url,
        env=env,
        secrets_lookup=secrets_lookup,
    )
    if rest_cfg is None:
        return {
            "files": [],
            "warnings": ["GitLab attachment fetch skipped: REST URL/token not configured"],
            "skipped": "no_rest_config",
        }

    api_base, token = rest_cfg
    origin = _origin_from_api_base(api_base)
    project_path = parsed["project"].strip("/")

    parsed_origin = urllib.parse.urlparse(origin)
    handlers: list[Any] = [_SENDER._NoRedirectHandler()]
    if _SENDER._is_loopback_host(parsed_origin.hostname):
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    open_fn = urlopen_fn or opener.open

    dest = Path(dest_dir)
    _private_mkdir(dest)

    files: list[dict[str, Any]] = []
    warnings: list[str] = []

    for idx, up in enumerate(upload_paths[:max_files], start=1):
        url = f"{origin}/{project_path}{up}"
        req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": token}, method="GET")
        try:
            with open_fn(req, timeout=timeout) as resp:
                data = resp.read(max_bytes + 1)
        except urllib.error.HTTPError as exc:
            warnings.append(f"attachment download failed ({up}): HTTP {exc.code}")
            continue
        except (urllib.error.URLError, TimeoutError, OSError, _SENDER.HandoffError) as exc:
            detail = str(exc).replace(token, "[REDACTED]") if token else str(exc)
            warnings.append(f"attachment download failed ({up}): {detail[:180]}")
            continue

        if len(data) > max_bytes:
            warnings.append(f"attachment skipped ({up}): exceeds {max_bytes} bytes limit")
            continue

        out_path = dest / _safe_filename(up, idx)
        try:
            fd = os.open(str(out_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
        except OSError as exc:
            warnings.append(f"attachment write failed ({up}): {exc}")
            continue

        files.append({
            "url_path": up,
            "local_path": str(out_path),
            "bytes": len(data),
        })

    if len(upload_paths) > max_files:
        warnings.append(f"attachment fetch capped at {max_files} files ({len(upload_paths)} referenced)")

    return {"files": files, "warnings": warnings}
