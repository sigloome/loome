"""GitLab issue & note media extractor, fetcher, and authenticated upload downloader.

Reuses `adapters/gitlab/intake/hooks.py` (`parse_issue_ref`) and `adapters/gitlab/handoff/sender.py`
credential/host resolution. Never logs tokens or query strings, restricts token use to the
configured GitLab host (`URL_ENV_KEYS`), and refuses cross-host credential forwarding on redirects.
Python standard library only.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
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

_UPLOAD_PATH_RE = re.compile(
    r"^(?:/(?P<project>.+?))?/-/project/(?P<project_id>\d+)/uploads/(?P<secret>[A-Za-z0-9_-]+)/(?P<name>[^/?#]+)$"
    r"|^(?:(?P<proj_prefix>/.+?))?/uploads/(?P<secret2>[A-Za-z0-9_-]+)/(?P<name2>[^/?#]+)$"
)
_ISSUE_PROJECT_RE = re.compile(r"^/(.+?)(?:/-)?/issues/\d+(?:/|$)")
_GITLAB_ISSUE_PATH_RE = re.compile(r"^/.+?/-/issues/\d+(?:/|$)")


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
                _sanitize_url_for_log(resolved),
                code,
                f"refused cross-host credential redirect ({self._allowed_netloc} -> {parsed.netloc or '?'})",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _sanitize_url_for_log(raw_url: str) -> str:
    """Strip query string and fragment from a URL before including it in warnings/errors."""
    try:
        p = urllib.parse.urlparse(raw_url)
        if p.scheme and p.netloc:
            return urllib.parse.urlunparse((p.scheme, p.netloc, p.path, "", "", ""))
    except ValueError:
        pass
    return raw_url.split("?", 1)[0].split("#", 1)[0]


def _scrub_secret(text: str, secret: str | None) -> str:
    cleaned = re.sub(r"(https?://[^\s?]+)\?[^\s\"'<>]*", r"\1", str(text))
    if secret and secret in cleaned:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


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


def _origin_from_url(raw_url: str | None, *, allow_loopback: bool = True) -> str | None:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    parsed = urllib.parse.urlparse(raw_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        return None
    if parsed.scheme == "http":
        if not allow_loopback or not _SENDER._is_loopback_host(parsed.hostname):
            return None
    return f"{parsed.scheme}://{parsed.netloc}"


def _origin_from_api_base(api_base: str | None) -> str | None:
    if not api_base:
        return None
    parsed = urllib.parse.urlparse(api_base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def _configured_origin() -> str | None:
    cfg_url = _resolve_env_or_secret(_SENDER.URL_ENV_KEYS)
    cfg_api = _SENDER._normalize_api_base(cfg_url) if cfg_url else None
    return _origin_from_api_base(cfg_api)


def _glab_configured_origin(*, timeout: int = 5) -> str | None:
    """Resolve the default host configured in `glab` (`glab config get host`), normalized to origin."""
    try:
        proc = subprocess.run(
            ["glab", "config", "get", "host"],
            capture_output=True,
            text=True,
            check=False,
            env=_clean_glab_env(),
            timeout=min(timeout, 5),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = (proc.stdout or "").strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return None
    if not raw.startswith(("http://", "https://")):
        if "/" in raw or "?" in raw or "#" in raw:
            return None
        raw = f"https://{raw}"
    return _origin_from_url(raw, allow_loopback=False)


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
    """Resolve `(api_base, token)` strictly for the verified GitLab host.

    `TOKEN_ENV_KEYS` is ONLY used when `URL_ENV_KEYS` configures `cfg_origin` AND
    `cfg_origin.lower() == eff_origin.lower()` (never sending env tokens when no URL host is configured).
    """
    cfg_origin = _configured_origin()
    eff_origin = target_origin or cfg_origin
    if not eff_origin:
        return None, None
    if cfg_origin is not None and cfg_origin.lower() != eff_origin.lower():
        return None, None
    eff_api = _SENDER._normalize_api_base(eff_origin)
    if not eff_api:
        return None, None

    token: str | None = None
    if cfg_origin is not None and cfg_origin.lower() == eff_origin.lower():
        env_token = _resolve_env_or_secret(_SENDER.TOKEN_ENV_KEYS)
        if env_token:
            token = env_token

    if not token and allow_glab_token:
        host = urllib.parse.urlparse(eff_origin).hostname
        token = _glab_host_token(host, timeout=timeout)

    return eff_api, token


def _infer_project_from_web_url(web_url: str | None) -> tuple[str | None, str | None]:
    if not isinstance(web_url, str) or not web_url.strip():
        return None, None
    parsed = urllib.parse.urlparse(web_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None, None
    origin = f"{parsed.scheme}://{parsed.netloc}"
    m = _ISSUE_PROJECT_RE.match(parsed.path)
    proj = m.group(1).strip("/") if m else None
    return origin, proj


def extract_gitlab_media(
    text: str | None,
    *,
    web_url: str | None = None,
    project_path: str | None = None,
    origin: str = "",
) -> list[dict[str, Any]]:
    """Extract GitLab Markdown/HTML media refs and resolve `/uploads/...` & `/-/project/.../uploads/...` paths."""
    if not isinstance(text, str) or not text.strip():
        return []
    web_origin, inferred_proj = _infer_project_from_web_url(web_url)
    eff_proj = (project_path.strip("/") if isinstance(project_path, str) and project_path.strip() else None) or inferred_proj

    def _classify(raw_url: str) -> dict[str, Any] | None:
        cleaned = raw_url.strip() if isinstance(raw_url, str) else ""
        if not cleaned or cleaned.startswith(("data:", "javascript:", "mailto:", "#")):
            return None
        parsed = urllib.parse.urlparse(cleaned)
        if parsed.scheme and parsed.scheme not in ("http", "https"):
            return None
        if parsed.scheme in ("http", "https") and not parsed.netloc:
            return None

        path = parsed.path or ""
        upload_match = _UPLOAD_PATH_RE.match(path)
        extracted_proj = eff_proj
        secret: str | None = None
        filename: str | None = None

        if upload_match:
            if upload_match.group("secret"):
                secret = upload_match.group("secret")
                filename = urllib.parse.unquote(upload_match.group("name"))
                if upload_match.group("project"):
                    extracted_proj = upload_match.group("project").strip("/")
            else:
                secret = upload_match.group("secret2")
                filename = urllib.parse.unquote(upload_match.group("name2"))
                if upload_match.group("proj_prefix"):
                    extracted_proj = upload_match.group("proj_prefix").strip("/")
        else:
            filename = urllib.parse.unquote(Path(path).name) if path else ""

        if not filename:
            return None
        ext = os.path.splitext(filename)[1].lower()
        if ext in media_mod.IMAGE_EXTS:
            kind, mime = "image", media_mod.IMAGE_EXT_MIME[ext]
        elif ext in media_mod.VIDEO_EXTS:
            kind, mime = "video", media_mod.VIDEO_EXT_MIME[ext]
        else:
            return None

        source_url: str | None = None
        if parsed.scheme in ("http", "https"):
            source_url = urllib.parse.urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", parsed.query, ""))
        elif web_origin:
            if upload_match and not upload_match.group("project_id") and not upload_match.group("proj_prefix") and extracted_proj:
                encoded_name = urllib.parse.quote(filename, safe="")
                source_url = f"{web_origin}/{extracted_proj}/uploads/{secret}/{encoded_name}"
            else:
                norm_path = path if path.startswith("/") else f"/{path}"
                source_url = f"{web_origin}{norm_path}"

        rec: dict[str, Any] = {
            "name": filename,
            "kind": kind,
            "mime": mime,
            "source_url": source_url,
            "project_path": extracted_proj,
            "secret": secret,
            "origin": origin or "gitlab",
        }
        return {k: v for k, v in rec.items() if v is not None}

    found: list[dict[str, Any]] = []
    for m in media_mod._MD_LINK_RE.finditer(text):
        url = (m.group(3) or m.group(4) or "").strip()
        entry = _classify(url)
        if entry is not None:
            found.append(entry)
    for m in media_mod._HTML_MEDIA_TAG_RE.finditer(text):
        url = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        entry = _classify(url)
        if entry is not None:
            found.append(entry)
    return media_mod.merge_attachments([], found)


def _is_allowed_gitlab_origin(
    cand_origin: str | None,
    *,
    cfg_origin: str | None,
    eff_origin: str | None,
    has_custom_opener: bool,
    glab_origin: str | None = None,
) -> bool:
    """Return True only when `cand_origin` matches the verified GitLab host (`cfg_origin` or `glab_origin`)."""
    if not cand_origin:
        return False
    parsed = urllib.parse.urlparse(cand_origin)
    if parsed.scheme == "http":
        if not _SENDER._is_loopback_host(parsed.hostname):
            return False
        matches_cfg = cfg_origin is not None and cfg_origin.lower() == cand_origin.lower()
        if not (matches_cfg or has_custom_opener):
            return False
    trusted_origin = cfg_origin or glab_origin
    if trusted_origin is not None:
        return cand_origin.lower() == trusted_origin.lower()
    if eff_origin is not None and has_custom_opener:
        return cand_origin.lower() == eff_origin.lower()
    return False


def _parse_targets(
    issue_urls_or_refs: Any,
    *,
    cfg_origin: str | None,
    glab_origin: str | None,
    has_custom_opener: bool,
) -> tuple[list[dict[str, Any]], str | None, list[str]]:
    if isinstance(issue_urls_or_refs, str):
        raw_items = [issue_urls_or_refs]
    elif isinstance(issue_urls_or_refs, Iterable):
        raw_items = [x for x in issue_urls_or_refs if isinstance(x, str) and x.strip()]
    else:
        raw_items = []

    targets: list[dict[str, Any]] = []
    seen: set[str] = set()
    discovered_origin: str | None = cfg_origin or glab_origin
    warnings: list[str] = []

    for raw in raw_items:
        raw_origin = _origin_from_url(raw, allow_loopback=True)
        if raw.strip().startswith(("http://", "https://")) and raw_origin is None:
            warnings.append(f"refused non-HTTPS issue URL {_sanitize_url_for_log(raw)}")
            continue
        parsed = parse_issue_ref(raw, [raw])
        if parsed is None:
            continue
        if raw_origin is not None:
            if not _is_allowed_gitlab_origin(
                raw_origin,
                cfg_origin=cfg_origin,
                eff_origin=discovered_origin,
                has_custom_opener=has_custom_opener,
                glab_origin=glab_origin,
            ):
                warnings.append(f"skipped untrusted issue host {_sanitize_url_for_log(raw)}")
                continue
            if discovered_origin is None:
                discovered_origin = raw_origin

        key = parsed["target"]
        if key not in seen:
            seen.add(key)
            targets.append(parsed)
        elif parsed.get("url"):
            for existing in targets:
                if existing["target"] == key and not existing.get("url"):
                    existing["url"] = parsed["url"]
    return targets, discovered_origin, warnings


def _http_get_bytes(
    url: str,
    *,
    token: str | None,
    max_bytes: int,
    timeout: int,
    http_opener: Any = None,
    accept: str = "*/*",
    allow_loopback: bool = False,
) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"refused non-HTTP(S) media URL {_sanitize_url_for_log(url)!r}")
    if parsed.scheme == "http":
        if not allow_loopback or not _SENDER._is_loopback_host(parsed.hostname):
            raise ValueError(f"refused non-HTTPS remote URL {_sanitize_url_for_log(url)!r}")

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
    allow_loopback: bool,
) -> tuple[Any, str | None]:
    """Fetch JSON via injected `api_runner`, authenticated REST API, or `glab api`."""
    safe_ep = _sanitize_url_for_log(endpoint)
    if api_runner is not None:
        cmd = ["glab", "api", endpoint]
        try:
            proc = api_runner(cmd, capture_output=True, text=True, check=False, env=_clean_glab_env(), timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            return None, f"glab api {safe_ep} failed: {_scrub_secret(str(exc), token)[:200]}"
        if proc.returncode != 0:
            detail = _scrub_secret((proc.stderr or proc.stdout or "").strip(), token)[:200]
            return None, f"glab api {safe_ep} exited {proc.returncode}: {detail}"
        try:
            return json.loads(proc.stdout or ""), None
        except ValueError as exc:
            return None, f"glab api {safe_ep} returned invalid JSON: {exc}"

    if api_base and token:
        url = f"{api_base}/{endpoint.lstrip('/')}"
        try:
            raw = _http_get_bytes(
                url, token=token, max_bytes=4 * 1024 * 1024, timeout=timeout,
                http_opener=http_opener, accept="application/json", allow_loopback=allow_loopback,
            )
            return json.loads(raw.decode("utf-8", errors="replace")), None
        except urllib.error.HTTPError as exc:
            return None, f"GitLab API GET {safe_ep} failed (HTTP {exc.code})"
        except Exception as exc:  # noqa: BLE001
            return None, f"GitLab API GET {safe_ep} failed: {_scrub_secret(str(exc), token)[:200]}"

    cmd = ["glab", "api"]
    if hostname:
        cmd.extend(["--hostname", hostname])
    cmd.append(endpoint)
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, check=False, env=_clean_glab_env(), timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"glab api {safe_ep} failed: {exc}"
    if proc.returncode != 0:
        detail = _scrub_secret((proc.stderr or proc.stdout or "").strip(), token)[:200]
        return None, f"glab api {safe_ep} exited {proc.returncode}: {detail}"
    try:
        return json.loads(proc.stdout or ""), None
    except ValueError as exc:
        return None, f"glab api {safe_ep} returned invalid JSON: {exc}"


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
    allow_loopback: bool,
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
        url_origin = _origin_from_url(url, allow_loopback=allow_loopback)
        if not url_origin or not origin or url_origin.lower() != origin.lower():
            last_err = f"{name}: refused untrusted attachment host {_sanitize_url_for_log(url)}"
            continue
        send_token = token if token else None
        try:
            raw = _http_get_bytes(
                url, token=send_token, max_bytes=max_bytes, timeout=timeout,
                http_opener=http_opener, allow_loopback=allow_loopback,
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
            last_err = f"{name}: HTTP {exc.code} downloading {_sanitize_url_for_log(url)}"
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
    cfg_origin = _configured_origin()
    glab_origin = _glab_configured_origin(timeout=timeout) if cfg_origin is None else None
    has_custom_opener = http_opener is not None
    targets, target_origin, warnings = _parse_targets(
        issue_urls_or_refs,
        cfg_origin=cfg_origin,
        glab_origin=glab_origin,
        has_custom_opener=has_custom_opener,
    )

    existing_list = media_mod.strip_uncontained_paths(state_root, item_ref, existing or ())
    if target_origin is None:
        for entry in existing_list:
            cand = _origin_from_url(entry.get("source_url"), allow_loopback=True)
            if cand and _is_allowed_gitlab_origin(
                cand, cfg_origin=cfg_origin, eff_origin=None, has_custom_opener=has_custom_opener,
                glab_origin=glab_origin,
            ):
                target_origin = cand
                break

    eff_origin = cfg_origin or glab_origin or target_origin
    allow_loopback = bool(
        eff_origin
        and _origin_from_url(eff_origin, allow_loopback=True) == eff_origin
        and (
            (cfg_origin is not None and cfg_origin.lower() == eff_origin.lower())
            or has_custom_opener
        )
    )
    if eff_origin and not _is_allowed_gitlab_origin(
        eff_origin, cfg_origin=cfg_origin, eff_origin=eff_origin, has_custom_opener=has_custom_opener,
        glab_origin=glab_origin,
    ):
        eff_origin = None

    api_base, token = (
        _resolve_gitlab_auth(eff_origin, allow_glab_token=(api_runner is None), timeout=timeout)
        if eff_origin
        else (None, None)
    )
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
            allow_loopback=allow_loopback,
        )
        eff_web_url = issue_url
        if err:
            warnings.append(err)
        elif isinstance(issue_obj, dict):
            raw_web_url = issue_obj.get("web_url") if isinstance(issue_obj.get("web_url"), str) else None
            if raw_web_url:
                web_orig = _origin_from_url(raw_web_url, allow_loopback=True)
                if _is_allowed_gitlab_origin(
                    web_orig, cfg_origin=cfg_origin, eff_origin=eff_origin, has_custom_opener=has_custom_opener,
                    glab_origin=glab_origin,
                ):
                    eff_web_url = raw_web_url
                    if eff_origin is None and web_orig is not None:
                        eff_origin = web_orig
                        allow_loopback = has_custom_opener or (
                            cfg_origin is not None and cfg_origin.lower() == eff_origin.lower()
                        )
                        api_base, token = _resolve_gitlab_auth(
                            eff_origin, allow_glab_token=(api_runner is None), timeout=timeout,
                        )
                        hostname = urllib.parse.urlparse(eff_origin).hostname
            discovered.extend(
                extract_gitlab_media(
                    issue_obj.get("description") or "",
                    web_url=eff_web_url,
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
                allow_loopback=allow_loopback,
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
                    extract_gitlab_media(
                        body,
                        web_url=eff_web_url,
                        project_path=proj,
                        origin=note_origin,
                    )
                )
            if len(notes_obj) < NOTES_PER_PAGE:
                break

    merged = media_mod.merge_attachments(existing_list, discovered)
    if not merged:
        return [], warnings

    final_list: list[dict[str, Any]] = []
    for entry in media_mod.strip_uncontained_paths(state_root, item_ref, merged):
        lp = entry.get("local_path")
        if lp and media_mod.is_contained_attachment_path(state_root, item_ref, lp):
            cur = dict(entry)
            if cur.get("kind") == "video" and not cur.get("preview_path"):
                prev = media_mod.generate_video_preview(Path(lp))
                if prev is not None and media_mod.is_contained_attachment_path(state_root, item_ref, prev):
                    cur["preview_path"] = str(prev)
            final_list.append(cur)
            continue

        if not (entry.get("source_url") or (entry.get("project_path") and entry.get("secret"))):
            final_list.append(entry)
            continue

        entry_origin = _origin_from_url(entry.get("source_url"), allow_loopback=True) or eff_origin
        if not _is_allowed_gitlab_origin(
            entry_origin, cfg_origin=cfg_origin, eff_origin=eff_origin, has_custom_opener=has_custom_opener,
            glab_origin=glab_origin,
        ):
            warnings.append(
                f"{entry.get('name') or 'attachment'}: skipped download from untrusted or unconfigured host "
                f"{_sanitize_url_for_log(str(entry.get('source_url') or entry_origin or ''))}"
            )
            cleaned = dict(entry)
            cleaned.pop("local_path", None)
            cleaned.pop("preview_path", None)
            final_list.append(cleaned)
            continue

        downloaded, dl_err = _download_upload(
            entry,
            state_root=state_root,
            item_ref=item_ref,
            api_base=api_base,
            origin=eff_origin,
            token=token,
            timeout=timeout,
            http_opener=http_opener,
            allow_loopback=allow_loopback,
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

    return media_mod.strip_uncontained_paths(state_root, item_ref, media_mod.merge_attachments([], final_list)), warnings


def can_handle(item: dict[str, Any], existing: Iterable[dict[str, Any]] = ()) -> bool:
    """Return True only when `item` or `existing` belongs to GitLab (never generic external `/uploads/`)."""
    if not isinstance(item, dict):
        return False
    if item.get("source") == "gitlab":
        return True
    trusted_origin = _configured_origin()
    links = [link.strip() for link in (item.get("links") or ()) if isinstance(link, str) and link.strip()]
    atts = [att for att in (existing or ()) if isinstance(att, dict)]
    if trusted_origin is None and (
        any(_GITLAB_ISSUE_PATH_RE.match(urllib.parse.urlparse(lk).path) for lk in links)
        or any(att.get("project_path") and att.get("secret") for att in atts)
    ):
        trusted_origin = _glab_configured_origin()
    for link in links:
        parsed_link = urllib.parse.urlparse(link)
        if not parsed_link.scheme or not parsed_link.netloc:
            continue
        link_origin = f"{parsed_link.scheme}://{parsed_link.netloc}"
        if _GITLAB_ISSUE_PATH_RE.match(parsed_link.path):
            if trusted_origin is None or trusted_origin.lower() == link_origin.lower():
                return True
        if trusted_origin is not None and trusted_origin.lower() == link_origin.lower():
            if parse_issue_ref(None, [link]) is not None:
                return True
    for att in atts:
        if att.get("project_path") and att.get("secret"):
            if trusted_origin is None:
                return True
            src_origin = _origin_from_url(att.get("source_url"), allow_loopback=True)
            if src_origin is None or src_origin.lower() == trusted_origin.lower():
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
