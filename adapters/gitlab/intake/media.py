"""GitLab issue & note media fetcher and authenticated upload downloader.

Reuses `adapters/gitlab/intake/hooks.py` (`parse_issue_ref`) and `adapters/gitlab/handoff/sender.py`
credential/host resolution. Never logs tokens and refuses cross-host credential forwarding on redirects.
Python standard library only.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[2]
WORKFLOW_DIR = LOOME_ROOT / "core" / "delivery-workflow"
for _p in (str(LOOME_ROOT), str(WORKFLOW_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import media as media_mod  # noqa: E402

DEFAULT_TIMEOUT_S = 30
MAX_NOTE_PAGES = 5
NOTES_PER_PAGE = 100


def _load_sibling(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_HOOKS = _load_sibling(HERE / "hooks.py", "loome_gitlab_intake_hooks_media")
_SENDER = _load_sibling(HERE.parent / "handoff" / "sender.py", "loome_gitlab_handoff_sender_media")
parse_issue_ref = _HOOKS.parse_issue_ref


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse cross-host redirects and scheme downgrades when sending credentials."""

    def __init__(self, allowed_scheme: str, allowed_netloc: str) -> None:
        self._allowed_scheme = allowed_scheme.lower()
        self._allowed_netloc = allowed_netloc.lower()

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        parsed = urllib.parse.urlparse(resolved)
        if parsed.scheme.lower() != self._allowed_scheme or parsed.netloc.lower() != self._allowed_netloc:
            raise urllib.error.HTTPError(
                resolved,
                code,
                f"refused cross-host credential redirect ({self._allowed_netloc} -> {parsed.netloc or '?'})",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _scrub_secret(text: str, secret: str | None) -> str:
    if secret and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


def _clean_glab_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GLAB_CHECK_UPDATE"] = "false"
    env["GLAB_SEND_TELEMETRY"] = "false"
    env["GLAB_DEBUG_HTTP"] = "false"
    return env


def _resolve_env_or_secret(
    keys: tuple[str, ...],
    *,
    env: Mapping[str, str] | None = None,
    secrets_lookup: Callable[[str], str | None] | None = None,
) -> str | None:
    environ = os.environ if env is None else env
    lookup = secrets_lookup
    if lookup is None and env is None:
        lookup = _SENDER._default_secrets_lookup()
    for key in keys:
        val = environ.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if lookup is not None:
            try:
                sec = lookup(key)
            except Exception:  # noqa: BLE001
                sec = None
            if isinstance(sec, str) and sec.strip():
                return sec.strip()
    return None


def _origin_from_url(raw_url: str | None) -> str | None:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    parsed = urllib.parse.urlparse(raw_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        return None
    if parsed.scheme == "http" and not _SENDER._is_loopback_host(parsed.hostname):
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def _origin_from_api_base(api_base: str | None) -> str | None:
    if not api_base:
        return None
    parsed = urllib.parse.urlparse(api_base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def _glab_host_token(hostname: str | None, *, timeout: int = 10) -> str | None:
    """Best-effort host-scoped token lookup via `glab config get token --host <hostname>`."""
    if not hostname or any(ch.isspace() for ch in hostname):
        return None
    try:
        proc = subprocess.run(
            ["glab", "config", "get", "token", "--host", hostname],
            capture_output=True,
            text=True,
            check=False,
            env=_clean_glab_env(),
            timeout=min(timeout, 10),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    tok = (proc.stdout or "").strip()
    return tok if tok else None


def _resolve_gitlab_auth(
    target_origin: str | None,
    *,
    allow_glab_token: bool = True,
    timeout: int = DEFAULT_TIMEOUT_S,
) -> tuple[str | None, str | None]:
    """Resolve `(api_base, token)` safely for `target_origin`.

    When a configured URL (`URL_ENV_KEYS`) exists, tokens from `TOKEN_ENV_KEYS` are only used
    against that configured host so credentials are never sent to unrelated URLs.
    """
    cfg_url = _resolve_env_or_secret(_SENDER.URL_ENV_KEYS)
    cfg_api = _SENDER._normalize_api_base(cfg_url) if cfg_url else None
    cfg_origin = _origin_from_api_base(cfg_api)

    eff_origin = target_origin or cfg_origin
    if not eff_origin:
        return None, None
    eff_api = _SENDER._normalize_api_base(eff_origin)
    if not eff_api:
        return None, None

    token: str | None = None
    env_token = _resolve_env_or_secret(_SENDER.TOKEN_ENV_KEYS)
    if env_token:
        if cfg_origin is None or cfg_origin.lower() == eff_origin.lower():
            token = env_token

    if not token and allow_glab_token:
        host = urllib.parse.urlparse(eff_origin).hostname
        token = _glab_host_token(host, timeout=timeout)

    return eff_api, token


def _parse_targets(issue_urls_or_refs: Any) -> tuple[list[dict[str, Any]], str | None]:
    if isinstance(issue_urls_or_refs, str):
        raw_items = [issue_urls_or_refs]
    elif isinstance(issue_urls_or_refs, Iterable):
        raw_items = [x for x in issue_urls_or_refs if isinstance(x, str) and x.strip()]
    else:
        raw_items = []

    targets: list[dict[str, Any]] = []
    seen: set[str] = set()
    discovered_origin: str | None = None

    for raw in raw_items:
        origin = _origin_from_url(raw)
        if origin and discovered_origin is None:
            discovered_origin = origin
        parsed = parse_issue_ref(raw, [raw])
        if parsed is None:
            continue
        key = parsed["target"]
        if key not in seen:
            seen.add(key)
            targets.append(parsed)
        elif parsed.get("url"):
            for existing in targets:
                if existing["target"] == key and not existing.get("url"):
                    existing["url"] = parsed["url"]
    return targets, discovered_origin


def _http_get_bytes(
    url: str,
    *,
    token: str | None,
    max_bytes: int,
    timeout: int,
    http_opener: Any = None,
    accept: str = "*/*",
) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"refused non-HTTP(S) media URL {url!r}")
    if parsed.scheme == "http" and not _SENDER._is_loopback_host(parsed.hostname):
        raise ValueError(f"refused non-HTTPS remote URL {url!r}")

    headers: dict[str, str] = {"Accept": accept}
    if token:
        headers["PRIVATE-TOKEN"] = token
    req = urllib.request.Request(url, headers=headers, method="GET")

    if http_opener is not None:
        open_fn = http_opener.open if hasattr(http_opener, "open") else http_opener
        ctx = open_fn(req, timeout=timeout)
    else:
        handlers: list[Any] = [_SafeRedirectHandler(parsed.scheme, parsed.netloc)]
        if _SENDER._is_loopback_host(parsed.hostname):
            handlers.append(urllib.request.ProxyHandler({}))
        opener = urllib.request.build_opener(*handlers)
        ctx = opener.open(req, timeout=timeout)

    with ctx as resp:
        geturl = getattr(resp, "geturl", None)
        if callable(geturl) and token:
            final_url = geturl()
            if isinstance(final_url, str) and final_url:
                fp = urllib.parse.urlparse(final_url)
                if fp.scheme.lower() != parsed.scheme.lower() or fp.netloc.lower() != parsed.netloc.lower():
                    raise ValueError(
                        f"refused cross-host credential redirect ({parsed.netloc} -> {fp.netloc or '?'})"
                    )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise media_mod.MediaError(
                    f"remote media exceeds max size ({total} > {max_bytes} bytes)",
                    "usage",
                )
            chunks.append(chunk)
        return b"".join(chunks)


def _fetch_api_json(
    endpoint: str,
    *,
    api_base: str | None,
    token: str | None,
    hostname: str | None,
    timeout: int,
    api_runner: Callable[..., Any] | None,
    http_opener: Any,
) -> tuple[Any, str | None]:
    """Fetch JSON via injected `api_runner`, authenticated REST API, or `glab api`."""
    if api_runner is not None:
        cmd = ["glab", "api", endpoint]
        try:
            proc = api_runner(cmd, capture_output=True, text=True, check=False, env=_clean_glab_env(), timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            return None, f"glab api {endpoint} failed: {_scrub_secret(str(exc), token)[:200]}"
        if proc.returncode != 0:
            detail = _scrub_secret((proc.stderr or proc.stdout or "").strip(), token)[:200]
            return None, f"glab api {endpoint} exited {proc.returncode}: {detail}"
        try:
            return json.loads(proc.stdout or ""), None
        except ValueError as exc:
            return None, f"glab api {endpoint} returned invalid JSON: {exc}"

    if api_base and token:
        url = f"{api_base}/{endpoint.lstrip('/')}"
        try:
            raw = _http_get_bytes(
                url, token=token, max_bytes=4 * 1024 * 1024, timeout=timeout,
                http_opener=http_opener, accept="application/json",
            )
            return json.loads(raw.decode("utf-8", errors="replace")), None
        except urllib.error.HTTPError as exc:
            return None, f"GitLab API GET {endpoint} failed (HTTP {exc.code})"
        except Exception as exc:  # noqa: BLE001
            return None, f"GitLab API GET {endpoint} failed: {_scrub_secret(str(exc), token)[:200]}"

    cmd = ["glab", "api"]
    if hostname:
        cmd.extend(["--hostname", hostname])
    cmd.append(endpoint)
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, check=False, env=_clean_glab_env(), timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"glab api {endpoint} failed: {exc}"
    if proc.returncode != 0:
        detail = _scrub_secret((proc.stderr or proc.stdout or "").strip(), token)[:200]
        return None, f"glab api {endpoint} exited {proc.returncode}: {detail}"
    try:
        return json.loads(proc.stdout or ""), None
    except ValueError as exc:
        return None, f"glab api {endpoint} returned invalid JSON: {exc}"


def _download_upload(
    entry: dict[str, Any],
    *,
    state_root: str | Path,
    item_ref: str,
    api_base: str | None,
    origin: str | None,
    token: str | None,
    timeout: int,
    http_opener: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    kind = entry.get("kind")
    max_bytes = media_mod.MAX_VIDEO_BYTES if kind == "video" else media_mod.MAX_IMAGE_BYTES
    candidates: list[str] = []
    proj = entry.get("project_path")
    secret = entry.get("secret")
    name = entry.get("name") or "attachment"
    source_url = entry.get("source_url")

    if api_base and proj and secret:
        enc_proj = urllib.parse.quote(str(proj), safe="")
        enc_name = urllib.parse.quote(str(name), safe="")
        candidates.append(f"{api_base}/projects/{enc_proj}/uploads/{secret}/{enc_name}")
    if origin and proj and secret:
        enc_name = urllib.parse.quote(str(name), safe="")
        web_upload = f"{origin}/{str(proj).strip('/')}/uploads/{secret}/{enc_name}"
        if web_upload not in candidates:
            candidates.append(web_upload)
    if isinstance(source_url, str) and source_url.strip() and source_url.strip() not in candidates:
        candidates.append(source_url.strip())

    if not candidates:
        return None, f"no downloadable URL for attachment {name!r}"

    last_err: str | None = None
    for url in candidates:
        url_origin = _origin_from_url(url)
        send_token = token if (token and origin and url_origin and url_origin.lower() == origin.lower()) else None
        try:
            raw = _http_get_bytes(
                url, token=send_token, max_bytes=max_bytes, timeout=timeout, http_opener=http_opener,
            )
            saved = media_mod.store_attachment_bytes(
                state_root,
                item_ref,
                str(name),
                raw,
                origin=str(entry.get("origin") or "gitlab"),
                source_url=source_url or url,
                project_path=proj,
                secret=secret,
            )
            return saved, None
        except urllib.error.HTTPError as exc:
            last_err = f"{name}: HTTP {exc.code} downloading {url}"
            if exc.code == 404:
                continue
            break
        except (media_mod.MediaError, urllib.error.URLError, ValueError, OSError) as exc:
            last_err = f"{name}: {_scrub_secret(str(exc), token)}"
            break
    return None, last_err


def fetch_issue_media(
    state_root: str | Path,
    item_ref: str,
    issue_urls_or_refs: Any,
    *,
    existing: Iterable[dict[str, Any]] = (),
    timeout: int = DEFAULT_TIMEOUT_S,
    api_runner: Callable[..., Any] | None = None,
    http_opener: Any = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Fetch full GitLab issue + non-system notes media and materialize files under `<state-root>/attachments/`."""
    warnings: list[str] = []
    targets, target_origin = _parse_targets(issue_urls_or_refs)

    # Also infer origin from any pre-recorded remote attachment URLs.
    existing_list = [dict(e) for e in (existing or ()) if isinstance(e, dict)]
    if target_origin is None:
        for entry in existing_list:
            cand = _origin_from_url(entry.get("source_url"))
            if cand:
                target_origin = cand
                break

    api_base, token = _resolve_gitlab_auth(
        target_origin,
        allow_glab_token=(api_runner is None),
        timeout=timeout,
    )
    eff_origin = target_origin or _origin_from_api_base(api_base)
    hostname = urllib.parse.urlparse(eff_origin).hostname if eff_origin else None

    discovered: list[dict[str, Any]] = []
    for target in targets:
        proj = target["project"]
        iid = target["iid"]
        enc_proj = urllib.parse.quote(proj, safe="")
        issue_url = target.get("url") or (f"{eff_origin}/{proj}/-/issues/{iid}" if eff_origin else None)

        issue_obj, err = _fetch_api_json(
            f"projects/{enc_proj}/issues/{iid}",
            api_base=api_base,
            token=token,
            hostname=hostname,
            timeout=timeout,
            api_runner=api_runner,
            http_opener=http_opener,
        )
        if err:
            warnings.append(err)
        elif isinstance(issue_obj, dict):
            web_url = issue_obj.get("web_url") if isinstance(issue_obj.get("web_url"), str) else issue_url
            if eff_origin is None:
                eff_origin = _origin_from_url(web_url)
                if eff_origin and not api_base:
                    api_base, token = _resolve_gitlab_auth(eff_origin, allow_glab_token=(api_runner is None), timeout=timeout)
                    hostname = urllib.parse.urlparse(eff_origin).hostname
            discovered.extend(
                media_mod.extract_markdown_media(
                    issue_obj.get("description") or "",
                    web_url=web_url,
                    project_path=proj,
                    origin="gitlab:description",
                )
            )
        else:
            warnings.append(f"unexpected issue payload for {target['target']}")

        for page in range(1, MAX_NOTE_PAGES + 1):
            notes_obj, note_err = _fetch_api_json(
                f"projects/{enc_proj}/issues/{iid}/notes?per_page={NOTES_PER_PAGE}&page={page}",
                api_base=api_base,
                token=token,
                hostname=hostname,
                timeout=timeout,
                api_runner=api_runner,
                http_opener=http_opener,
            )
            if note_err:
                warnings.append(note_err)
                break
            if not isinstance(notes_obj, list):
                break
            for note in notes_obj:
                if not isinstance(note, dict) or note.get("system") is True:
                    continue
                body = note.get("body")
                if not isinstance(body, str) or not body.strip():
                    continue
                note_id = note.get("id")
                note_origin = f"gitlab:note:{note_id}" if note_id is not None else "gitlab:note"
                discovered.extend(
                    media_mod.extract_markdown_media(
                        body,
                        web_url=issue_url,
                        project_path=proj,
                        origin=note_origin,
                    )
                )
            if len(notes_obj) < NOTES_PER_PAGE:
                break

    merged = media_mod.merge_attachments(existing_list, discovered)
    if not merged:
        return [], warnings

    # Re-resolve auth once more if issue payload revealed eff_origin.
    if eff_origin and not token:
        api_base, token = _resolve_gitlab_auth(eff_origin, allow_glab_token=(api_runner is None), timeout=timeout)

    final_list: list[dict[str, Any]] = []
    for entry in merged:
        lp = entry.get("local_path")
        if lp:
            p = Path(lp)
            if not p.is_symlink() and p.is_file():
                cur = dict(entry)
                if cur.get("kind") == "video" and not cur.get("preview_path"):
                    prev = media_mod.generate_video_preview(p)
                    if prev is not None:
                        cur["preview_path"] = str(prev)
                final_list.append(cur)
                continue
        if not (entry.get("source_url") or (entry.get("project_path") and entry.get("secret"))):
            final_list.append(entry)
            continue

        entry_origin = _origin_from_url(entry.get("source_url")) or eff_origin
        entry_api = _SENDER._normalize_api_base(entry_origin) if entry_origin else api_base
        entry_token = token if (entry_origin and eff_origin and entry_origin.lower() == eff_origin.lower()) else None
        if entry_token is None and entry_origin:
            entry_api, entry_token = _resolve_gitlab_auth(
                entry_origin, allow_glab_token=(api_runner is None), timeout=timeout,
            )

        downloaded, dl_err = _download_upload(
            entry,
            state_root=state_root,
            item_ref=item_ref,
            api_base=entry_api,
            origin=entry_origin,
            token=entry_token,
            timeout=timeout,
            http_opener=http_opener,
        )
        if downloaded is not None:
            final_list.append(downloaded)
        else:
            if dl_err:
                warnings.append(dl_err)
            cleaned = dict(entry)
            cleaned.pop("local_path", None)
            cleaned.pop("preview_path", None)
            final_list.append(cleaned)

    return media_mod.merge_attachments([], final_list), warnings


def can_handle(item: dict[str, Any], existing: Iterable[dict[str, Any]] = ()) -> bool:
    """Return True when `item` or its existing attachments belong to GitLab."""
    if not isinstance(item, dict):
        return False
    if item.get("source") == "gitlab":
        return True
    if parse_issue_ref(item.get("ref"), item.get("links")) is not None:
        return True
    for att in existing or ():
        if isinstance(att, dict) and (att.get("project_path") or att.get("secret") or "/uploads/" in str(att.get("source_url") or "")):
            return True
    return False


def fetch_item_media(
    state_root: str | Path,
    item_ref: str,
    item: dict[str, Any],
    *,
    existing: Iterable[dict[str, Any]] = (),
    timeout: int = DEFAULT_TIMEOUT_S,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Adapter hook called by `core/delivery-workflow/media.py:materialize_for_item`."""
    refs: list[str] = []
    if item.get("source") == "gitlab" and isinstance(item.get("ref"), str) and item["ref"].strip():
        refs.append(item["ref"].strip())
    for link in item.get("links") or ():
        if isinstance(link, str) and link.strip():
            refs.append(link.strip())
    return fetch_issue_media(state_root, item_ref, refs, existing=existing, timeout=timeout)
