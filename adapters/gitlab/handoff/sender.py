"""GitLab handoff sender supporting injected MCP/custom clients and live GitLab REST API v4.

Resolves live REST credentials from environment variables (`GITLAB_TOKEN`,
`GITLAB_TOKEN`, `GITLAB_PERSONAL_ACCESS_TOKEN`) or loome's configured secret resolver
(`install/loome_install/secrets.py`), together with an explicitly configured host URL
(`base_url` argument or `GITLAB_API_URL`, `GITLAB_URL`, `GITLAB_API_URL`,
`GITLAB_URL`). Never derives a target host from untrusted draft metadata or issue links.
When no client and no live credentials/URL are available, delegates to
`handler.deliver(..., client=None)` which raises `HandoffError(..., "client_missing")`
so `mode: "auto"` callbacks defer cleanly to a pending draft.

Python standard library only.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[2]
if str(LOOME_ROOT) not in sys.path:
    sys.path.insert(0, str(LOOME_ROOT))

from core.handoff.drafts import HandoffError  # noqa: E402

DEFAULT_TIMEOUT = 30
TOKEN_ENV_KEYS = ("GITLAB_TOKEN", "GITLAB_TOKEN", "GITLAB_PERSONAL_ACCESS_TOKEN")
URL_ENV_KEYS = ("GITLAB_API_URL", "GITLAB_URL", "GITLAB_API_URL", "GITLAB_URL")
_LOOPBACK_HOSTS = frozenset(("127.0.0.1", "localhost", "::1"))


def _is_loopback_host(hostname: str | None) -> bool:
    if not isinstance(hostname, str):
        return False
    return hostname.strip().lower() in _LOOPBACK_HOSTS


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP 3xx redirects so PRIVATE-TOKEN is never forwarded elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise HandoffError(f"GitLab REST redirect refused (HTTP {code})", "send_failed")


def _load_handler():
    handler_path = HERE.parent / "callback" / "handler.py"
    spec = importlib.util.spec_from_file_location("loome_gitlab_callback_handler", handler_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {handler_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _default_secrets_lookup() -> Callable[[str], str | None] | None:
    """Reuse loome's existing secret resolver chain (`~/.loome/secrets.env` + env) without duplicating parsing."""
    install_dir = LOOME_ROOT / "install"
    if not install_dir.is_dir():
        return None
    if str(install_dir) not in sys.path:
        sys.path.insert(0, str(install_dir))
    try:
        from loome_install import secrets as secrets_mod  # noqa: PLC0415

        loome_home = Path(os.environ.get("LOOME_HOME") or Path.home() / ".loome").expanduser()
        return secrets_mod.resolver_chain(loome_home, commands=False)
    except Exception:  # noqa: BLE001 - missing or unreadable secret store degrades cleanly to no_live_client
        return None


def _normalize_api_base(raw_url: str) -> str | None:
    if not isinstance(raw_url, str):
        return None
    stripped = raw_url.strip()
    if not stripped:
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in stripped):
        return None
    if "?" in stripped or "#" in stripped or ";" in stripped:
        return None
    cleaned = stripped.rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None
    if parsed.params or parsed.query or parsed.fragment:
        return None
    try:
        _ = parsed.port
    except ValueError:
        return None
    if parsed.scheme == "http" and not _is_loopback_host(parsed.hostname):
        return None
    if cleaned.endswith("/api/v4"):
        return cleaned
    return f"{cleaned}/api/v4"


def resolve_rest_config(
    draft: dict[str, Any] | None = None,
    *,
    base_url: str | None = None,
    env: Mapping[str, str] | None = None,
    secrets_lookup: Callable[[str], str | None] | None = None,
) -> tuple[str, str] | None:
    """Resolve `(api_base_url, token)` from env/loome secrets + explicit host URL, or return None if unconfigured."""
    del draft  # Never derive target host from untrusted draft metadata or issue links.
    environ: Mapping[str, str] = os.environ if env is None else env
    lookup = secrets_lookup
    if lookup is None and env is None:
        lookup = _default_secrets_lookup()

    def _get(key: str) -> str | None:
        val = environ.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if lookup is not None:
            try:
                sec = lookup(key)
            except Exception:  # noqa: BLE001 - degrade cleanly when secret store cannot be read
                sec = None
            if isinstance(sec, str) and sec.strip():
                return sec.strip()
        return None

    token = next((v for k in TOKEN_ENV_KEYS if (v := _get(k))), None)
    if not token:
        return None

    raw_url = (
        base_url.strip()
        if isinstance(base_url, str) and base_url.strip()
        else next((v for k in URL_ENV_KEYS if (v := _get(k))), None)
    )
    api_base = _normalize_api_base(raw_url) if raw_url else None
    if not api_base:
        return None
    return api_base, token


class GitLabRestClient:
    """Minimal stdlib GitLab REST API v4 client matching `handler.deliver` tool names."""

    def __init__(
        self,
        api_base: str,
        token: str,
        *,
        timeout: int = DEFAULT_TIMEOUT,
        urlopen_fn: Callable[..., Any] | None = None,
    ) -> None:
        norm = _normalize_api_base(api_base)
        if not norm:
            raise HandoffError(f"invalid GitLab API URL {api_base!r}", "usage")
        if not isinstance(token, str) or not token.strip():
            raise HandoffError("GitLab REST client requires a non-empty token", "client_missing")
        self.api_base = norm
        self._token = token.strip()
        self.timeout = timeout
        parsed = urllib.parse.urlparse(self.api_base)
        handlers: list[Any] = [_NoRedirectHandler()]
        if _is_loopback_host(parsed.hostname):
            handlers.append(urllib.request.ProxyHandler({}))
        self._opener = urllib.request.build_opener(*handlers)
        self._urlopen = urlopen_fn or self._opener.open

    def _scrub(self, text: str) -> str:
        if self._token and self._token in text:
            return text.replace(self._token, "[REDACTED]")
        return text

    def _request(self, method: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.api_base}{path}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "PRIVATE-TOKEN": self._token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self._urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace").strip()
            except Exception:  # noqa: BLE001
                detail = str(exc.reason)
            detail = self._scrub(detail)[:300]
            raise HandoffError(
                f"GitLab REST {method} {path} failed (HTTP {exc.code}): {detail}",
                "send_failed",
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            detail = self._scrub(str(exc))
            raise HandoffError(
                f"GitLab REST {method} {path} connection failed: {detail}",
                "send_failed",
            ) from None
        text = raw.decode("utf-8", errors="replace").strip() if isinstance(raw, (bytes, bytearray)) else str(raw).strip()
        if not text:
            return {"ok": True}
        try:
            parsed = json.loads(text)
        except ValueError:
            return {"ok": True, "raw": text[:300]}
        return parsed if isinstance(parsed, dict) else {"ok": True, "data": parsed}

    def create_issue_note(self, *, project_id: str, issue_iid: str, body: str) -> dict[str, Any]:
        proj = urllib.parse.quote(str(project_id), safe="")
        iid = urllib.parse.quote(str(issue_iid), safe="")
        return self._request("POST", f"/projects/{proj}/issues/{iid}/notes", {"body": body})

    def upload_file(self, *, project_id: str, file_path: str | Path) -> dict[str, Any]:
        """Upload a local image file to GitLab (`POST /projects/:id/uploads`) via stdlib multipart/form-data."""
        import stat  # noqa: PLC0415
        import uuid  # noqa: PLC0415

        dw_dir = str(LOOME_ROOT / "core" / "delivery-workflow")
        if dw_dir not in sys.path:
            sys.path.append(dw_dir)
        import media as media_mod  # noqa: PLC0415

        path = Path(file_path)
        if path.is_symlink():
            raise HandoffError(f"GitLab upload refused: {path.name} is a symlink", "send_failed")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(path), flags)
        except OSError as exc:
            raise HandoffError(f"GitLab upload refused: cannot open {path.name}: {exc}", "send_failed") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > media_mod.MAX_CALLBACK_MEDIA_BYTES:
                raise HandoffError(f"GitLab upload refused: {path.name} invalid size or type", "send_failed")
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                data = fh.read(media_mod.MAX_CALLBACK_MEDIA_BYTES + 1)
        finally:
            if fd >= 0:
                os.close(fd)
        if not data or len(data) > media_mod.MAX_CALLBACK_MEDIA_BYTES:
            raise HandoffError(f"GitLab upload refused: {path.name} exceeds size limit", "send_failed")
        mime = media_mod.sniff_image_bytes(data)
        if mime is None:
            raise HandoffError(f"GitLab upload refused: {path.name} failed image magic-byte check", "send_failed")
        safe_name = "".join(
            ch for ch in path.name
            if ch not in ('"', "\\", ";", "\r", "\n") and ord(ch) >= 0x20 and ord(ch) != 0x7F
        ) or "screenshot.png"
        boundary = f"----loome-{uuid.uuid4().hex}"
        parts = [
            f"--{boundary}\r\n".encode("ascii"),
            f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'.encode("utf-8"),
            f"Content-Type: {mime}\r\n\r\n".encode("ascii"),
            data,
            f"\r\n--{boundary}--\r\n".encode("ascii"),
        ]
        body = b"".join(parts)
        proj = urllib.parse.quote(str(project_id), safe="")
        req_path = f"/projects/{proj}/uploads"
        url = f"{self.api_base}{req_path}"
        headers = {
            "PRIVATE-TOKEN": self._token,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
        }
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with self._urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace").strip()
            except Exception:  # noqa: BLE001
                detail = str(exc.reason)
            detail = self._scrub(detail)[:300]
            raise HandoffError(
                f"GitLab REST POST {req_path} failed (HTTP {exc.code}): {detail}",
                "send_failed",
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            detail = self._scrub(str(exc))
            raise HandoffError(
                f"GitLab REST POST {req_path} connection failed: {detail}",
                "send_failed",
            ) from None
        text = raw.decode("utf-8", errors="replace").strip() if isinstance(raw, (bytes, bytearray)) else str(raw).strip()
        try:
            parsed = json.loads(text) if text else {}
        except ValueError as exc:
            raise HandoffError(f"GitLab upload returned non-JSON response: {exc}", "send_failed") from None
        if not isinstance(parsed, dict) or not (parsed.get("markdown") or parsed.get("url")):
            raise HandoffError("GitLab upload response missing markdown/url", "send_failed")
        return {
            "markdown": parsed.get("markdown"),
            "url": parsed.get("url"),
            "full_path": parsed.get("full_path"),
            "alt": parsed.get("alt") or safe_name,
        }

    def update_issue(self, *, project_id: str, issue_iid: str, **fields: Any) -> dict[str, Any]:
        proj = urllib.parse.quote(str(project_id), safe="")
        iid = urllib.parse.quote(str(issue_iid), safe="")
        payload: dict[str, Any] = {}
        for k, v in fields.items():
            if k == "labels" and isinstance(v, list):
                payload[k] = ",".join(str(x) for x in v)
            else:
                payload[k] = v
        return self._request("PUT", f"/projects/{proj}/issues/{iid}", payload)


def build_rest_client(
    draft: dict[str, Any] | None = None,
    *,
    base_url: str | None = None,
    env: Mapping[str, str] | None = None,
    secrets_lookup: Callable[[str], str | None] | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> GitLabRestClient | None:
    cfg = resolve_rest_config(draft, base_url=base_url, env=env, secrets_lookup=secrets_lookup)
    if cfg is None:
        return None
    api_base, token = cfg
    return GitLabRestClient(api_base, token, timeout=timeout, urlopen_fn=urlopen_fn)


def send(
    draft: dict[str, Any],
    *,
    dry_run: bool = False,
    client: Any = None,
    apply_updates: bool | None = None,
    base_url: str | None = None,
    env: Mapping[str, str] | None = None,
    secrets_lookup: Callable[[str], str | None] | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    state_root: str | Path | None = None,
    relay_id: str | None = None,
) -> dict[str, Any]:
    """Deliver (or dry-run) a GitLab issue callback draft via injected client or live REST API."""
    eff_client = client
    if not dry_run and eff_client is None:
        eff_client = build_rest_client(
            draft,
            base_url=base_url,
            env=env,
            secrets_lookup=secrets_lookup,
            urlopen_fn=urlopen_fn,
            timeout=timeout,
        )
    return _load_handler().deliver(
        draft,
        client=eff_client,
        dry_run=dry_run,
        apply_updates=apply_updates,
        state_root=state_root,
        relay_id=relay_id,
    )
